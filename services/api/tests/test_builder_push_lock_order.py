"""A builder write and a version push of one parent take its identity in one order."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from test_benchmark_builder_tools import CAPABILITY, DOMAIN
from test_campaign_follow_asks import _committed
from test_chat_plugin_access import _own_pick, _start
from test_custom_benchmark_rounds_api import OWNER
from test_dataset_reads_api import _digest, _publication
from test_plugin_runs_api import ADMIN, CODEX_PICK, _credential, _with_gateway
from test_task_qa_api import runtime
from test_transaction_lock_order import _deadlocks

from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
)
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.services import benchmark_builder_tools, forks, plugin_runs
from ge_api.services.bundles import archive_dir, ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

PLUGIN = "benchmark-builder"


class SetupStop(AssertionError):
    """The scene never reached its crossing, so no lock order was tested."""


async def _parent_in_benchmark(factory, bundle_storage, tmp_path):
    """A catalog task the owner published and also holds directly in a benchmark,
    with its V2 upload; the parent, the benchmark id and that upload."""
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    slug = f"build-{uuid4().hex[:12]}"
    root = write_bundle(tmp_path / slug, name=f"acme/{slug}")
    async with factory() as seed:
        dataset = await _publication(seed, name=f"b-{slug}", seed=slug, task_count=1)
        parent = (
            await ingest_bundle(seed, bundle_storage, principal, root, layered=True)
        ).task
        parent.provenance = TaskProvenance.BENCHMARK_REFERENCE
        parent.state = ReviewState.ACCEPTED
        parent.visibility = TaskVisibility.BENCHMARK
        seed.add(
            CanonicalDatasetTask(
                dataset_id=dataset,
                ordinal=0,
                source_task_id=slug,
                harbor_name=f"acme/{slug}",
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


async def _builder_chat(http, api_app, factory, monkeypatch, parent, benchmark_id):
    """The owner's builder chat on that benchmark, a list of the parent shown in one
    turn and confirmed in the next; the runtime path, headers, turn and list ids."""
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
                "picks": [{"task_id": str(parent.task_id), "reason": "fits"}],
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


# Review (Sonnet, builder PR) invalid: no PostgreSQL event says a session began to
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
    raise SetupStop("the push never waited on a PostgreSQL lock")


async def test_a_build_and_a_push_of_its_parent_never_deadlock(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """The build holds its benchmark and is about to fork the canonical parent when an
    admin pushes its V2, whose save moves that benchmark: both finish in turn."""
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
        with _deadlocks(isolated_engine) as deadlocks:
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
            try:
                await asyncio.wait_for(reached.wait(), timeout=10)
            except TimeoutError as exc:
                build.cancel()
                raise SetupStop("the build never reached its fork") from exc
            push = asyncio.create_task(
                http.post(
                    "/bundles",
                    files={"bundle": ("task.tar.gz", payload, "application/gzip")},
                    headers=as_user(ADMIN),
                )
            )
            async with factory() as observer:
                try:
                    await _lock_waits(observer, push, holder[0])
                finally:
                    release.set()
            built, pushed = await asyncio.wait_for(
                asyncio.gather(build, push), timeout=30
            )
    if deadlocks:
        pytest.fail(
            f"RED-WITNESS builder-push 40P01={len(deadlocks)} "
            f"statuses=build:{built.status_code},push:{pushed.status_code}"
        )
    assert built.status_code == 200, built.text
    assert built.json()["status"] in ("built", "building"), built.text
    assert pushed.status_code == 201, pushed.text


async def test_a_build_reads_its_list_as_it_stands_after_the_session_lock(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """The parents' lock reads the list before the session lock; the build, after it,
    still sees a pick another call settled in between."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        parent, benchmark_id, _ = await _parent_in_benchmark(
            factory, bundle_storage, tmp_path
        )
        _, _, turn_id, list_id = await _builder_chat(
            http, api_app, factory, monkeypatch, parent, benchmark_id
        )
    pick = str(parent.task_id)
    async with factory() as build, factory() as other:
        session_id = (await other.get(TaskQaProposal, UUID(list_id))).session_id
        conversation = await build.get(TaskQaSession, session_id)
        turn = await build.get(TaskQaTurn, UUID(turn_id))
        held = await benchmark_builder_tools.lock_built_benchmark(
            build, conversation, "build_benchmark", {"list_id": list_id}
        )
        assert held == {(parent.org, parent.name)}
        settled = await other.get(TaskQaProposal, UUID(list_id))
        settled.result = {**settled.result, "picks": {pick: {"status": "refused"}}}
        await other.commit()
        tools = benchmark_builder_tools.BuilderTools(
            build,
            bundle_storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            conversation,
            turn,
            held,
        )
        (listing,) = await tools._lists()
        assert pick in listing.result.get("picks", {}), "RED-STALE list read early"
        await build.rollback()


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
