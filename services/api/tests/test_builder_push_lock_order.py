"""A builder write and a version push of one parent take its identity in one order,
and a build that drops forks from a published benchmark returns their runs."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from test_benchmark_builder_tools import CAPABILITY, DOMAIN
from test_campaign_follow_asks import _committed
from test_chat_plugin_access import _own_pick, _start
from test_custom_benchmark_rounds_api import OWNER
from test_dataset_reads_api import _digest, _member, _publication
from test_fork_run_returns import _counted, _fork, _scored
from test_plugin_runs_api import ADMIN, CODEX_PICK, _credential, _with_gateway
from test_task_qa_api import runtime
from test_transaction_lock_order import _deadlocks

from ge_api.custom_benchmark_limits import FORK_BATCH_LIMIT
from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    TaskRunReturn,
    User,
)
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession
from ge_api.services import (
    benchmark_builder_tools,
    fork_run_returns,
    forks,
    plugin_runs,
)
from ge_api.services.bundles import archive_dir, ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

PLUGIN = "benchmark-builder"


class SetupStop(AssertionError):
    """The scene never reached its crossing, so no lock order was tested."""


async def _parent_in_benchmark(factory, bundle_storage, tmp_path, org="acme"):
    """A catalog task the owner published under `org` and holds directly in a
    benchmark, with its V2 upload; the parent, the benchmark id and that upload."""
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    slug = f"build-{uuid4().hex[:12]}"
    root = write_bundle(tmp_path / slug, name=f"{org}/{slug}")
    async with factory() as seed:
        dataset = await _publication(seed, name=f"b-{slug}", seed=slug, task_count=1)
        parent = (
            await ingest_bundle(seed, bundle_storage, principal, root, layered=True)
        ).task
        parent.provenance = TaskProvenance.CONTRIBUTED
        parent.state = ReviewState.ACCEPTED
        parent.visibility = TaskVisibility.BENCHMARK
        seed.add(
            CanonicalDatasetTask(
                dataset_id=dataset,
                ordinal=0,
                source_task_id=slug,
                harbor_name=f"{org}/{slug}",
                bundle_path=f"tasks/{slug}",
                task_id=parent.task_id,
                task_digest=parent.digest,
                bundle_manifest_digest=_digest(slug),
                step_count=1,
                verifier_environment_mode="shared",
                environment_type="docker",
                criterion_count=1,
                dimensions=["correctness"],
                app_identities=[],
            )
        )
        benchmark = CustomBenchmark(
            owner_id=OWNER,
            name=f"builder-push-{slug}",
            domain_keys=[DOMAIN],
            capability_keys=[CAPABILITY],
            taxonomy_version="v1",
        )
        seed.add(benchmark)
        await seed.flush()
        seed.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=parent.task_id,
                task_digest=parent.digest,
            )
        )
        await seed.commit()
    (root / "instruction.md").write_text("Run the changed task.\n")
    return parent, benchmark.benchmark_id, archive_dir(root)


async def _say(http, session_id: str, text: str) -> None:
    """The owner sends one message at the conversation's current revision."""
    row = (
        await http.get(f"/task-qa/sessions/{session_id}", headers=as_user(OWNER))
    ).json()
    sent = await http.post(
        f"/task-qa/sessions/{session_id}/messages",
        json={
            "request_id": str(uuid4()),
            "message": text,
            "context_revision": row["context_revision"],
        },
        headers=as_user(OWNER),
    )
    if sent.status_code != 200:
        raise SetupStop(f"message refused: {sent.text}")


async def _builder_chat(
    http, api_app, factory, monkeypatch, parent, benchmark_id, more=(), keep=()
):
    """The owner's builder chat on that benchmark (None: a new one), a list of picks
    (*parent*, *more*) and kept members (*keep*) confirmed; path, headers and ids."""
    _with_gateway(api_app, monkeypatch)

    async def admit(*args, **kwargs):
        """Catalog admission is covered by plugin settings tests."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)
    credential = await _credential(http)
    saved = await http.put(
        f"/settings/plugins/{PLUGIN}",
        json={"launch": "everyone", **CODEX_PICK, "credential_id": credential},
        headers=as_user(ADMIN),
    )
    if saved.status_code != 200:
        raise SetupStop(f"plugin settings refused: {saved.text}")
    await _own_pick(http, OWNER, PLUGIN)
    started = await _start(http, OWNER, PLUGIN)
    if started.status_code != 201:
        raise SetupStop(f"chat refused: {started.text}")
    session_id = started.json()["session_id"]
    if benchmark_id is not None:
        async with factory() as seed:
            chat = await seed.get(TaskQaSession, UUID(session_id))
            chat.built_benchmark_id = benchmark_id
            await seed.commit()
    await _say(http, session_id, "Measure ledger work.")
    async with factory() as seed:
        path, headers = await runtime(seed, started.json())
    shown_turn = (await http.post(path + "/next", headers=headers)).json()
    shown = await http.post(
        path + "/tools",
        json={
            "turn_id": shown_turn["turn_id"],
            "name": "show_picks",
            "arguments": {
                "request_id": str(uuid4()),
                "name": "Ledger work",
                "description": "Ledger tasks.",
                "domain_keys": [DOMAIN],
                "capability_keys": [CAPABILITY],
                "picks": [
                    {"task_id": str(task.task_id), "reason": "fits"}
                    for task in (parent, *more)
                    if task is not None
                ],
                "keep": [str(task_id) for task_id in keep],
            },
        },
        headers=headers,
    )
    if shown.status_code != 200:
        raise SetupStop(f"show_picks refused: {shown.text}")
    done = await http.post(
        path + "/events",
        json={
            "event_id": str(uuid4()),
            "turn_id": shown_turn["turn_id"],
            "kind": "completed",
            "payload": {},
        },
        headers=headers,
    )
    if done.status_code != 200:
        raise SetupStop(f"turn did not complete: {done.text}")
    await _say(http, session_id, "Yes, build it.")
    turn = (await http.post(path + "/next", headers=headers)).json()
    if turn.get("command") != "turn":
        raise SetupStop(f"no second turn: {turn}")
    return path, headers, turn["turn_id"], shown.json()["list_id"]


# Review (PR 2801) invalid: no PostgreSQL event says a session began to
# wait on a lock, so this bounded check mirrors `_wait_locked`; tests are outside the
# polling rule (`scripts/polling_guard/common.py`), as `_wait_locked`'s note records.
async def _lock_waits(observer, pending: asyncio.Task, holder: int) -> None:
    """Require a session waiting on a lock the paused build's backend `holder` holds."""
    for _ in range(200):
        waiting = await observer.scalar(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE :holder = ANY(pg_blocking_pids(pid))"
            ).bindparams(holder=holder)
        )
        await observer.rollback()
        if waiting:
            return
        if pending.done():
            break
        await asyncio.sleep(0.01)
    raise SetupStop("nothing waited on a lock the paused build held")


async def _settle(tasks: list[asyncio.Task]) -> None:
    """Cancel the calls still running and await them all, so none outlives the test."""
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_a_build_and_a_push_of_its_parent_never_deadlock(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """The build holds its benchmark and is about to fork the parent when the parent's
    owner pushes V2, whose save moves that benchmark: both finish in turn."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        parent, benchmark_id, payload = await _parent_in_benchmark(
            factory, bundle_storage, tmp_path
        )
        path, headers, turn_id, list_id = await _builder_chat(
            http, api_app, factory, monkeypatch, parent, benchmark_id
        )
        reached, release = asyncio.Event(), asyncio.Event()
        fork = benchmark_builder_tools.fork_for_user
        holder: list[int] = []

        async def paused(*args, **named):
            """The build holds its benchmark row and has not forked yet."""
            holder.append(await args[0].scalar(sa.text("SELECT pg_backend_pid()")))
            reached.set()
            await release.wait()
            return await fork(*args, **named)

        monkeypatch.setattr(benchmark_builder_tools, "fork_for_user", paused)
        tasks: list[asyncio.Task] = []
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                build = asyncio.create_task(
                    http.post(
                        path + "/tools",
                        json={
                            "turn_id": turn_id,
                            "name": "build_benchmark",
                            "arguments": {"list_id": list_id},
                        },
                        headers=headers,
                    )
                )
                tasks.append(build)
                try:
                    await asyncio.wait_for(reached.wait(), timeout=10)
                except TimeoutError as exc:
                    raise SetupStop("the build never reached its fork") from exc
                push = asyncio.create_task(
                    http.post(
                        "/bundles",
                        files={"bundle": ("task.tar.gz", payload, "application/gzip")},
                        headers=as_user(OWNER),
                    )
                )
                tasks.append(push)
                async with factory() as observer:
                    await _lock_waits(observer, push, holder[0])
                release.set()
                built, pushed = await asyncio.wait_for(
                    asyncio.gather(build, push), timeout=30
                )
            finally:
                release.set()
                await _settle(tasks)
    if deadlocks:
        pytest.fail(
            f"RED-WITNESS builder-push 40P01={len(deadlocks)} "
            f"statuses=build:{built.status_code},push:{pushed.status_code}"
        )
    assert built.status_code == 200, built.text
    assert built.json()["status"] == "built", built.text
    assert list(built.json()["added"]) == [str(parent.task_id)], built.text
    assert pushed.status_code == 201, pushed.text


# Review (PR 2801) invalid: a write count here survives moving the check after the first
# fork, because fork_for_user forks inside a begin_nested savepoint that rolls back on
# the raise. The route's no-write outcome is held by
# test_a_list_changed_before_its_fork_says_build_again_and_writes_nothing.
async def test_a_fork_outside_the_held_identities_fails_the_whole_call(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """A parent whose identity the caller did not lock first fails the call, so no
    pick is settled as refused and a retry locks again."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    parent, _, _ = await _parent_in_benchmark(factory, bundle_storage, tmp_path)
    async with factory() as session:
        with pytest.raises(ValueError, match="changed; build again"):
            await forks.fork_for_user(
                session,
                bundle_storage,
                Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
                [parent.task_id],
                within=frozenset(),
            )
        await session.rollback()


async def _pause_fork(monkeypatch):
    """Stop the build at its fork; the pause event, the release and the build's pid."""
    reached, release = asyncio.Event(), asyncio.Event()
    fork = benchmark_builder_tools.fork_for_user
    holder: list[int] = []

    async def paused(*args, **named):
        """The build holds its locks and has not forked yet."""
        holder.append(await args[0].scalar(sa.text("SELECT pg_backend_pid()")))
        reached.set()
        await release.wait()
        return await fork(*args, **named)

    monkeypatch.setattr(benchmark_builder_tools, "fork_for_user", paused)
    return reached, release, holder


async def test_a_build_and_a_page_fork_of_its_parent_never_deadlock(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """The build is about to fork a parent whose org sorts after the owner's when the
    owner forks it from its page, which takes the fork name first: both finish."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        parent, benchmark_id, _ = await _parent_in_benchmark(
            factory, bundle_storage, tmp_path, org=f"zz{uuid4().hex[:8]}"
        )
        path, headers, turn_id, list_id = await _builder_chat(
            http, api_app, factory, monkeypatch, parent, benchmark_id
        )
        reached, release, holder = await _pause_fork(monkeypatch)
        tasks: list[asyncio.Task] = []
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                build = asyncio.create_task(
                    http.post(
                        path + "/tools",
                        json={
                            "turn_id": turn_id,
                            "name": "build_benchmark",
                            "arguments": {"list_id": list_id},
                        },
                        headers=headers,
                    )
                )
                tasks.append(build)
                try:
                    await asyncio.wait_for(reached.wait(), timeout=10)
                except TimeoutError as exc:
                    raise SetupStop("the build never reached its fork") from exc
                page = asyncio.create_task(
                    http.post(
                        "/forks",
                        json={"task_ids": [str(parent.task_id)]},
                        headers=as_user(OWNER),
                    )
                )
                tasks.append(page)
                async with factory() as observer:
                    await _lock_waits(observer, page, holder[0])
                release.set()
                built, forked = await asyncio.wait_for(
                    asyncio.gather(build, page), timeout=30
                )
            finally:
                release.set()
                await _settle(tasks)
    if deadlocks:
        pytest.fail(
            f"RED-WITNESS builder-page-fork 40P01={len(deadlocks)} "
            f"statuses=build:{built.status_code},fork:{forked.status_code}"
        )
    assert built.status_code == 200, built.text
    assert built.json()["status"] == "built", built.text
    assert list(built.json()["added"]) == [str(parent.task_id)], built.text
    # Either passes: a page fork that named the free name before it waited is refused
    # (409), and one that named it after the build gets the next free name (201).
    assert forked.status_code in (201, 409), forked.text


async def test_a_list_id_ending_in_a_newline_is_an_argument_refusal(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """The schema's pattern admits a final newline that `UUID` rejects: a 422."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        parent, benchmark_id, _ = await _parent_in_benchmark(
            factory, bundle_storage, tmp_path
        )
        path, headers, turn_id, list_id = await _builder_chat(
            http, api_app, factory, monkeypatch, parent, benchmark_id
        )
        built = await http.post(
            path + "/tools",
            json={
                "turn_id": turn_id,
                "name": "build_benchmark",
                "arguments": {"list_id": list_id + "\n"},
            },
            headers=headers,
        )
    assert built.status_code == 422, built.text


async def test_a_list_past_the_driver_bind_limit_still_locks_its_parents(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """A list of 32,768 unsettled picks, one past asyncpg's bind limit, locks the
    identities of the picks that are tasks."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        parent, benchmark_id, _ = await _parent_in_benchmark(
            factory, bundle_storage, tmp_path
        )
        _, _, _, list_id = await _builder_chat(
            http, api_app, factory, monkeypatch, parent, benchmark_id
        )
    async with factory() as seed:
        listing = await seed.get(TaskQaProposal, UUID(list_id))
        shown = listing.changes[0]
        listing.changes = [shown] + [
            {**shown, "task_id": str(uuid4())} for _ in range(32_767)
        ]
        session_id = listing.session_id
        await seed.commit()
    async with factory() as session:
        chat = await session.get(TaskQaSession, session_id)
        held = await benchmark_builder_tools._lock_build_parents(
            session,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            bundle_storage,
            chat,
            {"list_id": list_id},
        )
        await session.rollback()
    assert (parent.org, parent.name) in held.identities


async def test_a_list_changed_before_its_fork_says_build_again_and_writes_nothing(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """When the locked set misses a parent the build forks, the 422 tells the agent to
    build again and the benchmark the call made is rolled back."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        parent, _, _ = await _parent_in_benchmark(factory, bundle_storage, tmp_path)
        path, headers, turn_id, list_id = await _builder_chat(
            http, api_app, factory, monkeypatch, parent, None
        )

        async def stale(*args, **named):
            """The list changed after this lock set was read."""
            return benchmark_builder_tools.BuildLock(frozenset(), {})

        monkeypatch.setattr(benchmark_builder_tools, "_lock_build_parents", stale)
        owned = (
            sa.select(sa.func.count())
            .select_from(CustomBenchmark)
            .where(CustomBenchmark.owner_id == OWNER)
        )
        async with factory() as check:
            before = await check.scalar(owned)
        built = await http.post(
            path + "/tools",
            json={
                "turn_id": turn_id,
                "name": "build_benchmark",
                "arguments": {"list_id": list_id},
            },
            headers=headers,
        )
    assert built.status_code == 422, built.text
    assert "build again" in built.json()["detail"], built.text
    async with factory() as check:
        listing = await check.get(TaskQaProposal, UUID(list_id))
        chat = await check.get(TaskQaSession, listing.session_id)
        after = await check.scalar(owned)
    assert chat.built_benchmark_id is None
    assert after == before, "the benchmark the build made was kept"


async def test_a_build_after_a_parallel_build_locks_the_benchmark_it_made(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """Two builds of one list in one message: the second waits on the first, then locks
    the benchmark the first made before its session row, or a shown list deadlocks."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        parent, _, _ = await _parent_in_benchmark(factory, bundle_storage, tmp_path)
        path, headers, turn_id, list_id = await _builder_chat(
            http, api_app, factory, monkeypatch, parent, None
        )
        reached, release, holder = await _pause_fork(monkeypatch)
        finishing, finish = asyncio.Event(), asyncio.Event()
        project = benchmark_builder_tools.project_before_locks
        finishes: list[int] = []

        async def paused(*args, **named):
            """The second build holds its session row and has not locked members."""
            finishes.append(await args[0].scalar(sa.text("SELECT pg_backend_pid()")))
            if len(finishes) == 2:
                finishing.set()
                await finish.wait()
            return await project(*args, **named)

        monkeypatch.setattr(benchmark_builder_tools, "project_before_locks", paused)
        build = {
            "turn_id": turn_id,
            "name": "build_benchmark",
            "arguments": {"list_id": list_id},
        }
        show = {
            "turn_id": turn_id,
            "name": "show_picks",
            "arguments": {
                "request_id": str(uuid4()),
                "name": "Ledger work",
                "description": "Ledger tasks.",
                "domain_keys": [DOMAIN],
                "capability_keys": [CAPABILITY],
                "picks": [{"task_id": str(parent.task_id), "reason": "fits"}],
            },
        }
        tasks: list[asyncio.Task] = []
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                first = asyncio.create_task(
                    http.post(path + "/tools", json=build, headers=headers)
                )
                tasks.append(first)
                try:
                    await asyncio.wait_for(reached.wait(), timeout=10)
                except TimeoutError as exc:
                    raise SetupStop("the first build never reached its fork") from exc
                second = asyncio.create_task(
                    http.post(path + "/tools", json=build, headers=headers)
                )
                tasks.append(second)
                async with factory() as observer:
                    await _lock_waits(observer, second, holder[0])
                release.set()
                made = await asyncio.wait_for(first, timeout=30)
                if made.status_code != 200:
                    raise SetupStop(f"the first build failed: {made.text}")
                try:
                    await asyncio.wait_for(finishing.wait(), timeout=10)
                except TimeoutError as exc:
                    raise SetupStop(
                        "the second build never reached its finish"
                    ) from exc
                shown = asyncio.create_task(
                    http.post(path + "/tools", json=show, headers=headers)
                )
                tasks.append(shown)
                async with factory() as observer:
                    await _lock_waits(observer, shown, finishes[1])
                finish.set()
                built, picked = await asyncio.wait_for(
                    asyncio.gather(second, shown), timeout=30
                )
            finally:
                release.set()
                finish.set()
                await _settle(tasks)
    statuses = f"second:{built.status_code},show:{picked.status_code}"
    if deadlocks or 500 in (built.status_code, picked.status_code):
        pytest.fail(
            f"RED-WITNESS builder-stale-target 40P01={len(deadlocks)} "
            f"statuses={statuses}"
        )
    assert built.status_code == 200, built.text
    assert picked.status_code == 200, picked.text


async def test_a_build_locks_only_the_identities_of_the_chunk_it_forks(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """A list of FORK_BATCH_LIMIT + 1 unsettled picks: while the call forks the first
    chunk, the last pick's identity stays free for any other writer."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        parent, benchmark_id, _ = await _parent_in_benchmark(
            factory, bundle_storage, tmp_path
        )
        more = [
            (await _parent_in_benchmark(factory, bundle_storage, tmp_path))[0]
            for _ in range(FORK_BATCH_LIMIT)
        ]
        last = more[-1]
        path, headers, turn_id, list_id = await _builder_chat(
            http, api_app, factory, monkeypatch, parent, benchmark_id, more
        )
        reached, release, _ = await _pause_fork(monkeypatch)
        tasks: list[asyncio.Task] = []
        try:
            build = asyncio.create_task(
                http.post(
                    path + "/tools",
                    json={
                        "turn_id": turn_id,
                        "name": "build_benchmark",
                        "arguments": {"list_id": list_id},
                    },
                    headers=headers,
                )
            )
            tasks.append(build)
            try:
                await asyncio.wait_for(reached.wait(), timeout=10)
            except TimeoutError as exc:
                raise SetupStop("the build never reached its fork") from exc
            async with factory() as observer:
                free = await observer.scalar(
                    sa.text(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"
                    ).bindparams(key=f"ge:task:{last.org}/{last.name}")
                )
                await observer.rollback()
            release.set()
            built = await asyncio.wait_for(build, timeout=30)
        finally:
            release.set()
            await _settle(tasks)
    if not free:
        pytest.fail(f"RED-WITNESS builder-chunk-locks pick {FORK_BATCH_LIMIT + 1} held")
    assert built.status_code == 200, built.text
    assert len(built.json()["added"]) == FORK_BATCH_LIMIT, built.text
    assert built.json()["remaining"] == 1, built.text
    assert built.json()["status"] == "building", built.text


async def test_a_build_whose_fork_name_a_page_fork_took_says_build_again(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """A page fork takes the name the build planned before the build locks it: the
    build's fork would need a name outside its lock set, so it writes nothing."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        parent, benchmark_id, _ = await _parent_in_benchmark(
            factory, bundle_storage, tmp_path
        )
        path, headers, turn_id, list_id = await _builder_chat(
            http, api_app, factory, monkeypatch, parent, benchmark_id
        )
        planned, release = asyncio.Event(), asyncio.Event()
        lock = benchmark_builder_tools.lock_task_identities

        async def paused(*args, **named):
            """The build has named its forks and locked nothing yet."""
            if not planned.is_set():
                planned.set()
                await release.wait()
            return await lock(*args, **named)

        monkeypatch.setattr(benchmark_builder_tools, "lock_task_identities", paused)
        forks_owned = (
            sa.select(sa.func.count()).select_from(Task).where(Task.org == OWNER)
        )
        tasks: list[asyncio.Task] = []
        try:
            build = asyncio.create_task(
                http.post(
                    path + "/tools",
                    json={
                        "turn_id": turn_id,
                        "name": "build_benchmark",
                        "arguments": {"list_id": list_id},
                    },
                    headers=headers,
                )
            )
            tasks.append(build)
            try:
                await asyncio.wait_for(planned.wait(), timeout=10)
            except TimeoutError as exc:
                raise SetupStop("the build never named its forks") from exc
            try:
                page = await asyncio.wait_for(
                    http.post(
                        "/forks",
                        json={"task_ids": [str(parent.task_id)]},
                        headers=as_user(OWNER),
                    ),
                    timeout=30,
                )
            except TimeoutError:
                pytest.fail(
                    "the page fork waited on the paused build, which held a lock "
                    "before its identities"
                )
            if page.status_code != 201:
                raise SetupStop(f"the page fork failed: {page.text}")
            async with factory() as check:
                before = await check.scalar(forks_owned)
            release.set()
            built = await asyncio.wait_for(build, timeout=30)
        finally:
            release.set()
            await _settle(tasks)
    async with factory() as check:
        after = await check.scalar(forks_owned)
        members = list(
            await check.scalars(
                sa.select(CustomBenchmarkTask.task_id).where(
                    CustomBenchmarkTask.benchmark_id == benchmark_id
                )
            )
        )
    assert built.status_code == 422, built.text
    assert "build again" in built.json()["detail"], built.text
    assert after == before, "the build forked under a name it never locked"
    assert members == [parent.task_id]


async def _published_with_forks(factory, count: int) -> SimpleNamespace:
    """The owner as an admin, whose published benchmark holds *count* scored, unedited
    forks of Library tasks and one Library task for a later list to keep."""
    async with factory() as seed:
        await seed.execute(
            sa.update(User).where(User.user_id == OWNER).values(role=Role.ADMIN)
        )
        dataset = await _publication(
            seed, name="source", seed="source", task_count=count + 1
        )
        parents: dict[UUID, UUID] = {}
        members: list[Task] = []
        for ordinal in range(count):
            parent = await _member(seed, dataset, ordinal=ordinal, seed="source")
            fork = await _fork(seed, parent, seed=f"fork-{ordinal}")
            await _scored(seed, fork, seed=f"on-fork-{ordinal}")
            parents[fork.task_id] = parent.task_id
            members.append(fork)
        kept = await _member(seed, dataset, ordinal=count, seed="source")
        benchmark = CustomBenchmark(
            owner_id=OWNER,
            name="holds-forks",
            domain_keys=[DOMAIN],
            capability_keys=[CAPABILITY],
            taxonomy_version="v1",
            visibility="public",
            published_at=datetime.now(UTC),
        )
        seed.add(benchmark)
        await seed.flush()
        seed.add_all(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
            for ordinal, task in enumerate((*members, kept))
        )
        # No app component is seeded, so no member may name an app at commit.
        await seed.execute(
            sa.update(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == dataset)
            .values(app_identities=[])
        )
        await seed.commit()
    return SimpleNamespace(
        dataset=dataset,
        benchmark_id=benchmark.benchmark_id,
        parents=parents,
        kept=kept.task_id,
    )


async def _member_ids(factory, benchmark_id: UUID) -> list[UUID]:
    """The benchmark's members as a session of its own reads them."""
    async with factory() as check:
        return list(
            await check.scalars(
                sa.select(CustomBenchmarkTask.task_id)
                .where(CustomBenchmarkTask.benchmark_id == benchmark_id)
                .order_by(CustomBenchmarkTask.ordinal)
            )
        )


async def _stored(factory, scene: SimpleNamespace) -> SimpleNamespace:
    """The committed members, each returned fork's parent, and the tasks whose runs
    the Library benchmark counts."""
    members = await _member_ids(factory, scene.benchmark_id)
    async with factory() as check:
        rows = await check.execute(
            sa.select(TaskRunReturn.fork_task_id, TaskRunReturn.parent_task_id)
        )
        returned = {fork: parent for fork, parent in rows.all()}
        counted = sorted(await _counted(check, scene.dataset))
    return SimpleNamespace(members=members, returned=returned, counted=counted)


def _all_returned(scene: SimpleNamespace) -> SimpleNamespace:
    """What is stored once the build dropped every fork and each one's run returned."""
    return SimpleNamespace(
        members=[scene.kept],
        returned=scene.parents,
        counted=sorted((parent, 1, 0) for parent in scene.parents.values()),
    )


async def test_a_build_that_drops_a_published_benchmarks_fork_returns_its_runs(
    api_app, isolated_engine, monkeypatch
):
    """An admin's confirmed list leaves a fork out of a published benchmark: the save
    holds and the fork's run counts on its Library parent."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    scene = await _published_with_forks(factory, 1)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        path, headers, turn_id, list_id = await _builder_chat(
            http,
            api_app,
            factory,
            monkeypatch,
            None,
            scene.benchmark_id,
            keep=(scene.kept,),
        )
        built = await http.post(
            path + "/tools",
            json={
                "turn_id": turn_id,
                "name": "build_benchmark",
                "arguments": {"list_id": list_id},
            },
            headers=headers,
        )
    assert built.status_code == 200, built.text
    assert built.json()["status"] == "built", built.text
    assert await _stored(factory, scene) == _all_returned(scene)


async def test_a_broker_that_leaves_during_the_returns_cuts_none_off(
    api_app, isolated_engine, monkeypatch
):
    """The build is committed before its first return, and a broker that disconnects
    while the returns run still leaves every dropped fork returned."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    scene = await _published_with_forks(factory, 2)
    gone = asyncio.Event()
    members_at_return: list[list[UUID]] = []
    real = fork_run_returns.return_runs

    async def leave_then_return(session, principal, storage, fork_task_id):
        """The broker hangs up as a return starts; the return itself is the real one."""
        members_at_return.append(await _member_ids(factory, scene.benchmark_id))
        gone.set()
        # Enough turns of the loop for a disconnect watcher to cancel what it guards.
        for _ in range(20):
            await asyncio.sleep(0)
        return await real(session, principal, storage, fork_task_id)

    async def leaving_app(scope, receive, send):
        """The API, whose caller disconnects when *gone* is set."""
        body_read = False

        async def receive_or_leave():
            """The request body as sent, then a disconnect."""
            nonlocal body_read
            if not body_read:
                message = await receive()
                body_read = not message.get("more_body", False)
                return message
            waits = {
                asyncio.ensure_future(receive()),
                asyncio.ensure_future(gone.wait()),
            }
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
            return {"type": "http.disconnect"}

        await api_app(scope, receive_or_leave, send)

    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        path, headers, turn_id, list_id = await _builder_chat(
            http,
            api_app,
            factory,
            monkeypatch,
            None,
            scene.benchmark_id,
            keep=(scene.kept,),
        )
    monkeypatch.setattr(fork_run_returns, "return_runs", leave_then_return)
    leaving = httpx.ASGITransport(app=leaving_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=leaving, base_url="http://testserver"
    ) as broker:
        await broker.post(
            path + "/tools",
            json={
                "turn_id": turn_id,
                "name": "build_benchmark",
                "arguments": {"list_id": list_id},
            },
            headers=headers,
        )

    # The build saved, so what follows judges the returns alone.
    assert await _member_ids(factory, scene.benchmark_id) == [scene.kept]
    assert await _stored(factory, scene) == _all_returned(scene)
    assert members_at_return == [[scene.kept], [scene.kept]]
