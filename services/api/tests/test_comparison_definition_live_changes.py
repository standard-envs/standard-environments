"""Comparison-definition wakes follow committed REST writes and their audiences."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, HTTPException, Request
from leaderboard_groups_support import comparison_document, seed_comparison_evidence
from run_groups_api_support import _benchmark as _published_dataset
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analyze_board_public import _round
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _digest
from test_dataset_groups import _create, _definition, _groups
from test_dataset_reads_api import CURATOR, READER
from test_fork_origin import NEW_BENCHMARK, _origin_version
from test_leaderboard_model_groups import _body as _model_body
from test_leaderboard_model_groups import _group as _model_group

from ge_api.db.tables import CustomBenchmarkTask, Task, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.deps import get_current_user, get_object_storage, get_session
from ge_api.routers import custom_benchmarks, datasets, forks, leaderboard_model_groups
from ge_api.services.dataset_groups import publish_campaign_group
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.live_changes import LIVE_CHANNEL, readable_subjects
from ge_api.testing import as_user, drain_score_queue, seed_dev_users
from ge_core.ports.identity import Role
from ge_core.ports.storage import ObjectStorage

GRANTEE = "comparison-definition-grantee"
GRANTEE_EMAIL = "comparison-grantee@example.test"
#: The wake a stored page key ask sends the control worker (`analyze_page_key_asks`).
PAGE_KEY_WAKE = "queue:analyze-page-keys"


class _CommitRejected(RuntimeError):
    """The route's transaction is rolled back at its commit boundary."""


class _RejectingCommitSession(AsyncSession):
    """Stand in for a write that fails and rolls back at commit."""

    async def commit(self) -> None:
        """Reject one explicitly armed commit after rolling back its transaction."""
        if self.info.pop("reject_commit", False):
            await super().rollback()
            raise _CommitRejected("test commit rejection")
        await super().commit()


async def _seed_benchmark(
    factory: async_sessionmaker[AsyncSession],
    *,
    evidence: bool = False,
    share_edit: bool | None = None,
) -> UUID:
    """Commit dev users, one benchmark, its optional evidence and optional grantee."""
    async with factory() as session:
        await seed_dev_users(session)
        session.add(
            User(
                user_id=GRANTEE,
                role=Role.CONTRIBUTOR,
                display_name="Comparison grantee",
                email=GRANTEE_EMAIL,
            )
        )
        await session.flush()
        if evidence:
            benchmark, _versions, _runs = await seed_comparison_evidence(session)
        else:
            benchmark, _tasks = await _benchmark(session, 1)
        if share_edit is not None:
            session.add(
                CustomBenchmarkShare(
                    benchmark_id=benchmark.benchmark_id,
                    user_id=GRANTEE,
                    granted_by=OWNER,
                    can_edit=share_edit,
                )
            )
        await session.commit()
        return benchmark.benchmark_id


def _app(
    factory: async_sessionmaker[AsyncSession],
    *,
    reject_write_commits: bool = False,
    storage: ObjectStorage | None = None,
) -> FastAPI:
    """Mount the real comparison routes with database-backed principals and sessions."""
    app = FastAPI()
    app.include_router(custom_benchmarks.router)
    app.include_router(datasets.router)
    app.include_router(leaderboard_model_groups.router)
    app.state.sessionmaker = factory
    identity = DatabasePrincipalRepository(factory)

    async def current_user(request: Request):
        """Resolve the test header from the same committed account rows
        as production.
        """
        principal = await identity.principal_for(request.headers.get("X-Dev-User", ""))
        if principal is None:
            raise HTTPException(401, "inactive account")
        return principal

    app.dependency_overrides[get_current_user] = current_user
    if storage is not None:
        app.include_router(forks.router)

        def fork_storage() -> ObjectStorage:
            """Use the same store that holds the committed origin's bundle."""
            return storage

        app.dependency_overrides[get_object_storage] = fork_storage
    if reject_write_commits:

        async def rejecting_session(request: Request) -> AsyncIterator[AsyncSession]:
            """Arm only writes; reads still finish through the regular commit path."""
            async with factory() as session:
                if request.method in {"PUT", "POST", "DELETE"}:
                    session.info["reject_commit"] = True
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

        app.dependency_overrides[get_session] = rejecting_session
    return app


@asynccontextmanager
async def _client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """Use the real ASGI route stack without starting app lifespan workers."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        yield client


@asynccontextmanager
async def _heard(engine) -> AsyncIterator[asyncio.Queue[str]]:
    """Listen on the real Postgres channel used by the live-events worker."""
    async with engine.connect() as connection:
        raw = (await connection.get_raw_connection()).driver_connection
        heard: asyncio.Queue[str] = asyncio.Queue()

        def receive(_connection, _pid, _channel: str, payload: str) -> None:
            """Queue the notification payload for the test to read."""
            heard.put_nowait(payload)

        await raw.add_listener(LIVE_CHANNEL, receive)
        try:
            yield heard
        finally:
            await raw.remove_listener(LIVE_CHANNEL, receive)


async def _sent(
    factory: async_sessionmaker[AsyncSession], heard: asyncio.Queue[str]
) -> list[str]:
    """Return committed subjects through a marker committed after the tested route."""
    async with factory() as marker:
        await marker.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, "end")))
        await marker.commit()
    sent: list[str] = []
    while (subject := await asyncio.wait_for(heard.get(), timeout=5)) != "end":
        sent.append(subject)
    return sent


def _private_subject(owner_id: UUID, user_id: str) -> str:
    """One account's private subscription to a comparison owner."""
    return f"comparison_definition:{owner_id}:{user_id}"


async def _definitions_sent(
    factory: async_sessionmaker[AsyncSession], heard: asyncio.Queue[str]
) -> list[str]:
    """Read committed definition wakes without counting unrelated live subjects."""
    return sorted(
        subject
        for subject in await _sent(factory, heard)
        if subject.startswith("comparison_definition:")
    )


def _model_write(settings: dict) -> dict:
    """Reuse the current REST recipe and ordered groups as an optimistic save body."""
    return {
        "version": settings["version"],
        "task_ids": settings["task_ids"],
        "groups": settings["groups"],
    }


async def test_comparison_subjects_use_public_or_self_recipient_admission(
    session, users
):
    """Public owner keys pass; a private key passes only for its named recipient."""
    owner_id = uuid4()
    public = f"comparison_definition:{owner_id}"
    owner_key = _private_subject(owner_id, users["contributor"])
    grantee_key = _private_subject(owner_id, users["reviewer"])
    stranger_key = _private_subject(owner_id, users["lab"])
    malformed = f"comparison_definition:not-a-uuid:{users['lab']}"
    forged = f"comparison_definition:{owner_id}:{users['reviewer']}:extra"

    principals = {
        user_id: await DatabasePrincipalRepository.read_principal(session, user_id)
        for user_id in (users["contributor"], users["reviewer"], users["lab"])
    }
    owner, grantee, stranger = (
        principals[users["contributor"]],
        principals[users["reviewer"]],
        principals[users["lab"]],
    )
    assert owner is not None and grantee is not None and stranger is not None
    assert await readable_subjects(
        session,
        owner,
        [public, owner_key, grantee_key, stranger_key, malformed, forged],
    ) == {public, owner_key}
    assert await readable_subjects(
        session,
        grantee,
        [public, owner_key, grantee_key, stranger_key, forged],
    ) == {public, grantee_key}
    assert await readable_subjects(
        session,
        stranger,
        [public, owner_key, grantee_key, stranger_key, forged],
    ) == {public, stranger_key}


async def test_saved_comparison_route_commits_private_wakes_and_noop_is_quiet(
    isolated_engine,
):
    """The actual saved-groups route changes REST data and wakes owner plus grantee."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    benchmark_id = await _seed_benchmark(factory, evidence=True, share_edit=False)
    app = _app(factory)
    path = f"/custom-benchmarks/{benchmark_id}/leaderboard/groups"
    base_subject = f"comparison_definition:{benchmark_id}"
    # The save marks the benchmark's boards, and their dropped page keys ask the worker.
    expected = sorted(
        [
            PAGE_KEY_WAKE,
            _private_subject(benchmark_id, OWNER),
            _private_subject(benchmark_id, GRANTEE),
        ]
    )

    async with _client(app) as client, _heard(isolated_engine) as heard:
        before = await client.get(path, headers=as_user(OWNER))
        assert before.status_code == 200, before.text
        old_groups = before.json()["groups"]
        added = comparison_document(before.json())
        saved = await client.put(
            path,
            headers=as_user(OWNER),
            json={"version": before.json()["version"], "groups": [*old_groups, added]},
        )
        assert saved.status_code == 200, saved.text

        owner_read = await client.get(path, headers=as_user(OWNER))
        grantee_read = await client.get(path, headers=as_user(GRANTEE))
        stranger_read = await client.get(path, headers=as_user(STRANGER))
        assert owner_read.status_code == grantee_read.status_code == 200
        assert stranger_read.status_code == 404
        assert added["group_id"] in {g["group_id"] for g in owner_read.json()["groups"]}
        assert added["group_id"] in {
            g["group_id"] for g in grantee_read.json()["groups"]
        }
        sent = await _sent(factory, heard)
        assert sorted(sent) == expected
        assert base_subject not in sent
        assert _private_subject(benchmark_id, STRANGER) not in sent

        unchanged = owner_read.json()
        no_op = await client.put(
            path,
            headers=as_user(OWNER),
            json={"version": unchanged["version"], "groups": unchanged["groups"]},
        )
        assert no_op.status_code == 200, no_op.text
        assert await _sent(factory, heard) == []


async def test_first_empty_model_setup_notifies_and_its_noop_does_not(isolated_engine):
    """Creating an empty model definition is a change; its identical re-save is not."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    benchmark_id = await _seed_benchmark(factory, share_edit=False)
    app = _app(factory)
    path = f"/custom-benchmarks/{benchmark_id}/leaderboard/model-groups/settings"
    expected = sorted(
        [
            _private_subject(benchmark_id, OWNER),
            _private_subject(benchmark_id, GRANTEE),
        ]
    )

    async with _client(app) as client, _heard(isolated_engine) as heard:
        before = await client.get(path, headers=as_user(OWNER))
        assert before.status_code == 200, before.text
        assert before.json()["settings_id"] is None
        saved = await client.put(
            path, headers=as_user(OWNER), json=_model_write(before.json())
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["settings_id"] is not None

        grantee_read = await client.get(path, headers=as_user(GRANTEE))
        assert grantee_read.status_code == 200, grantee_read.text
        assert grantee_read.json()["settings_id"] == saved.json()["settings_id"]
        assert sorted(await _sent(factory, heard)) == expected

        async with factory() as writer:
            offered = Task(
                org=OWNER,
                name=f"new-offer-{uuid4().hex}",
                version=1,
                digest=_digest(f"task-{uuid4()}"),
                archive_digest=_digest(f"archive-{uuid4()}"),
                contributor_id=OWNER,
                title="New offered task",
            )
            writer.add(offered)
            await writer.flush()
            writer.add(
                CustomBenchmarkTask(
                    benchmark_id=benchmark_id,
                    ordinal=1,
                    task_id=offered.task_id,
                    task_digest=offered.digest,
                )
            )
            await writer.commit()
        assert not any(
            subject.startswith("comparison_definition:")
            for subject in await _sent(factory, heard)
        )

        current = await client.get(path, headers=as_user(OWNER))
        assert current.json()["version"] != saved.json()["version"]
        no_op = await client.put(
            path, headers=as_user(OWNER), json=_model_write(current.json())
        )
        assert no_op.status_code == 200, no_op.text
        assert not any(
            subject.startswith("comparison_definition:")
            for subject in await _sent(factory, heard)
        )


async def _seed_dataset_pool(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[UUID, list[Task]]:
    """Commit a no-app dataset and one complete scored round."""
    async with factory() as seed:
        await seed_dev_users(seed)
        dataset_id, members = await _published_dataset(seed, count=2)
        await _round(seed, members)
        await drain_score_queue(seed, rebuild=False)
        await seed.commit()
        return dataset_id, members


async def test_public_dataset_model_save_wakes_dataset_readers(isolated_engine):
    """The first committed public Model setup wakes the dataset's readers."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset_id, _ = await _seed_dataset_pool(factory)
    path = f"/datasets/{dataset_id}/leaderboard/model-groups/settings"
    headers = as_user(CURATOR)
    params = {"kind": "public"}

    async with _client(_app(factory)) as client, _heard(isolated_engine) as heard:
        before = await client.get(path, headers=headers, params=params)
        assert before.status_code == 200, before.text
        assert before.json()["settings_id"] is None
        saved = await client.put(
            path, headers=headers, params=params, json=_model_write(before.json())
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["settings_id"] is not None
        assert await _definitions_sent(factory, heard) == [
            f"comparison_definition:{dataset_id}"
        ], "PUBLIC_DATASET_MODEL_SAVE_SUBJECT"


@pytest.mark.parametrize("kind,writer", [("public", CURATOR), ("custom", READER)])
async def test_dataset_group_definition_crud_wakes_its_audience(
    isolated_engine, kind, writer
):
    """Create, rename and delete through dataset routes with the matching audience."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset_id, members = await _seed_dataset_pool(factory)

    subject = (
        f"comparison_definition:{dataset_id}"
        if kind == "public"
        else _private_subject(dataset_id, writer)
    )
    async with _client(_app(factory)) as client, _heard(isolated_engine) as heard:
        definition = _definition(members)
        created = await _create(client, dataset_id, writer, definition, kind)
        assert created.status_code == 201, created.text
        assert await _definitions_sent(factory, heard) == [subject], (
            "DATASET_GROUP_CREATE_WAKE"
        )

        path = f"{_groups(dataset_id)}/{definition['group_id']}"
        renamed = await client.put(
            path,
            headers=as_user(writer),
            json={
                "version": created.json()["version"],
                "group": {**definition, "name": "Changed dataset comparison"},
            },
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "Changed dataset comparison"
        assert await _definitions_sent(factory, heard) == [subject], (
            "DATASET_GROUP_RENAME_WAKE"
        )

        deleted = await client.delete(path, headers=as_user(writer))
        assert deleted.status_code == 204, deleted.text
        assert await _definitions_sent(factory, heard) == [subject], (
            "DATASET_GROUP_DELETE_WAKE"
        )


async def test_community_group_publication_wakes_dataset_readers(isolated_engine):
    """The campaign writer wakes the public definition reader after commit."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset_id, _ = await _seed_dataset_pool(factory)

    async with _heard(isolated_engine) as heard, factory() as write:
        group_id = await publish_campaign_group(
            write, dataset_id, ("codex", "1.0.0", "openai", "gpt-test")
        )
        assert group_id is not None
        await write.commit()
        assert await _definitions_sent(factory, heard) == [
            f"comparison_definition:{dataset_id}"
        ], "COMMUNITY_GROUP_PUBLISH_WAKE"


async def test_existing_standard_group_edits_wake_owner_and_grantee(isolated_engine):
    """Rename, reorder and remove saved comparison groups with committed wakes."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    benchmark_id = await _seed_benchmark(factory, evidence=True, share_edit=False)
    path = f"/custom-benchmarks/{benchmark_id}/leaderboard/groups"
    expected = sorted(
        [_private_subject(benchmark_id, user) for user in (OWNER, GRANTEE)]
    )
    async with _client(_app(factory)) as client:
        before = await client.get(path, headers=as_user(OWNER))
        assert before.status_code == 200, before.text
        current = before.json()
        groups = [
            comparison_document(current, name="First comparison"),
            comparison_document(current, name="Second comparison"),
        ]
        seeded = await client.put(
            path,
            headers=as_user(OWNER),
            json={"version": current["version"], "groups": groups},
        )
        assert seeded.status_code == 200, seeded.text

        async with _heard(isolated_engine) as heard:
            current = seeded.json()
            first, second = groups
            renamed = {**first, "name": "Renamed comparison"}
            for requested in ([renamed, second], [second, renamed], [renamed]):
                saved = await client.put(
                    path,
                    headers=as_user(OWNER),
                    json={"version": current["version"], "groups": requested},
                )
                assert saved.status_code == 200, saved.text
                current = saved.json()
                assert [
                    group["name"] for group in current["groups"] if not group["legacy"]
                ] == [group["name"] for group in requested]
                assert await _definitions_sent(factory, heard) == expected, (
                    "STANDARD_GROUP_EDIT_WAKE"
                )


async def test_existing_model_group_rename_wakes_owner_and_grantee(isolated_engine):
    """Changing only the group's name still wakes both recipient readers."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    benchmark_id = await _seed_benchmark(factory, evidence=True, share_edit=False)
    path = f"/custom-benchmarks/{benchmark_id}/leaderboard/model-groups/settings"
    expected = sorted(
        [_private_subject(benchmark_id, user) for user in (OWNER, GRANTEE)]
    )
    async with _client(_app(factory)) as client:
        before = await client.get(path, headers=as_user(OWNER))
        assert before.status_code == 200, before.text
        group = _model_group()
        seeded = await client.put(
            path, headers=as_user(OWNER), json=_model_body(before.json(), [group])
        )
        assert seeded.status_code == 200, seeded.text

        async with _heard(isolated_engine) as heard:
            current = seeded.json()
            renamed = await client.put(
                path,
                headers=as_user(OWNER),
                json={
                    **_model_write(current),
                    "groups": [{**group, "name": "Renamed model"}],
                },
            )
            assert renamed.status_code == 200, renamed.text
            assert renamed.json()["task_ids"] == current["task_ids"]
            assert renamed.json()["groups"][0]["name"] == "Renamed model"
            assert await _definitions_sent(factory, heard) == expected, (
                "MODEL_GROUP_EDIT_WAKE"
            )


async def _create_membership_benchmark(
    client: httpx.AsyncClient, tasks: Sequence[Task] = ()
) -> UUID:
    """Create an owner benchmark with exact task references through the API."""
    response = await client.post(
        "/custom-benchmarks",
        headers=as_user(OWNER),
        json={
            **NEW_BENCHMARK,
            "name": "Member set",
            "tasks": [
                {"task_id": str(task.task_id), "digest": task.digest} for task in tasks
            ],
        },
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["benchmark_id"])


async def _membership_wakes(
    factory: async_sessionmaker[AsyncSession], heard: asyncio.Queue[str]
) -> list[str]:
    """Select comparison notifications from the committed membership transaction."""
    return [
        subject
        for subject in await _sent(factory, heard)
        if subject.startswith("comparison_definition:")
    ]


async def test_first_fork_member_wakes_empty_model_setup(
    isolated_engine, bundle_storage: ObjectStorage, tmp_path: Path
):
    """The real fork route wakes its owner before any saved Model page can do so."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        await seed_dev_users(session)
        parent = await _origin_version(session, bundle_storage, tmp_path / "origin")
        await session.commit()
    app = _app(factory, storage=bundle_storage)
    headers = as_user(OWNER)

    async with _client(app) as client:
        benchmark_id = await _create_membership_benchmark(client)
        summary_path = (
            f"/custom-benchmarks/{benchmark_id}/leaderboard/model-groups/summary"
        )
        before = await client.get(summary_path, headers=headers)
        assert before.status_code == 200, before.text
        assert before.json()["settings_id"] is None
        assert before.json()["task_count"] == 0

        async with _heard(isolated_engine) as heard:
            forked = await client.post(
                "/forks",
                headers=headers,
                json={
                    "task_ids": [str(parent.task_id)],
                    "benchmark_id": str(benchmark_id),
                },
            )
            assert forked.status_code == 201, forked.text
            after = await client.get(summary_path, headers=headers)
            assert after.status_code == 200, after.text
            assert after.json()["settings_id"] is None
            assert after.json()["task_count"] == 1
            assert await _membership_wakes(factory, heard) == [
                _private_subject(benchmark_id, OWNER)
            ], "APPEND_MEMBERSHIP_WAKE"


@pytest.mark.parametrize("case", ["drop-first", "drop-last", "reorder"])
async def test_member_order_wakes_on_a_drop_or_a_reorder(
    isolated_engine, bundle_storage: ObjectStorage, tmp_path: Path, case: str
):
    """A real PUT removes or reorders members, and each one wakes the editor."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        await seed_dev_users(session)
        tasks = [
            await _origin_version(
                session,
                bundle_storage,
                tmp_path / name,
                name=f"acme/{name}",
                pusher=OWNER,
            )
            for name in ("first", "second")
        ]
        await session.commit()
    app = _app(factory)
    headers = as_user(OWNER)

    async with _client(app) as client:
        benchmark_id = await _create_membership_benchmark(client, tasks)
        path = f"/custom-benchmarks/{benchmark_id}/tasks"
        before = [str(task.task_id) for task in tasks]
        asked = {
            "drop-first": before[1:],
            # The survivor keeps ordinal 0, so the UPDATE writes no row and only the
            # drop half of the guard can send the wake.
            "drop-last": before[:-1],
            "reorder": before[::-1],
        }[case]
        marker = {
            "drop-first": "DROP_FIRST_MEMBERSHIP_WAKE",
            "drop-last": "DROP_ONLY_MEMBERSHIP_WAKE",
            "reorder": "REORDER_MEMBERSHIP_WAKE",
        }[case]
        async with _heard(isolated_engine) as heard:
            saved = await client.put(
                path,
                headers=headers,
                json={"task_ids": asked, "expected_task_ids": before},
            )
            assert saved.status_code == 200, saved.text
            members = await client.get(path, headers=headers)
            assert members.status_code == 200, members.text
            assert [
                item["task"]["task_id"] for item in members.json()["items"]
            ] == asked
            # The choices read an open Model editor re-reads on that subject: its tasks
            # come from visible_benchmark_group_tasks, ordered by the members' ordinal.
            choices = await client.get(
                f"/custom-benchmarks/{benchmark_id}/leaderboard/model-groups/settings",
                headers=headers,
            )
            assert choices.status_code == 200, choices.text
            assert [item["task_id"] for item in choices.json()["tasks"]] == asked, (
                "EDITOR_SHOWS_THE_NEW_ORDER"
            )
            # Either change reaches the subject the model-groups editor subscribes on.
            assert await _membership_wakes(factory, heard) == [
                _private_subject(benchmark_id, OWNER)
            ], marker

        # An order that is already saved changes nothing, so the subject stays quiet.
        async with _heard(isolated_engine) as quiet:
            again = await client.put(
                path,
                headers=headers,
                json={"task_ids": asked, "expected_task_ids": asked},
            )
            assert again.status_code == 200, again.text
            assert await _membership_wakes(factory, quiet) == [], (
                "UNCHANGED_ORDER_STAYS_QUIET"
            )


async def test_fork_update_wakes_each_repointed_benchmark_and_its_audience(
    isolated_engine, bundle_storage: ObjectStorage, tmp_path: Path
):
    """An update moves both pins and wakes each benchmark's own audience."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        await seed_dev_users(session)
        session.add(User(user_id=GRANTEE, role=Role.CONTRIBUTOR, email=GRANTEE_EMAIL))
        parent = await _origin_version(session, bundle_storage, tmp_path / "v1")
        await session.commit()
    app = _app(factory, storage=bundle_storage)
    headers = as_user(OWNER)

    async with _client(app) as client:
        forked = await client.post(
            "/forks",
            headers=headers,
            json={"task_ids": [str(parent.task_id)], "new_benchmark": NEW_BENCHMARK},
        )
        assert forked.status_code == 201, forked.text
        fork_id = forked.json()["forks"][0]["task_id"]
        benchmark_id = UUID(forked.json()["benchmark"]["benchmark_id"])
        async with factory() as session:
            old_fork = await session.get_one(Task, UUID(fork_id))
            newer = await _origin_version(
                session, bundle_storage, tmp_path / "v2", text="Updated instructions."
            )
            assert newer.version == 2
            await session.commit()
        second_id = await _create_membership_benchmark(client, [old_fork])
        granted = await client.put(
            f"/custom-benchmarks/{second_id}/shares",
            headers=headers,
            json={"email": GRANTEE_EMAIL, "can_edit": False},
        )
        assert granted.status_code == 204, granted.text

        async with _heard(isolated_engine) as heard:
            updated = await client.post(
                f"/forks/{fork_id}/update", headers=headers, json={"to_version": 2}
            )
            assert updated.status_code == 201, updated.text
            updated_id = updated.json()["task_id"]
            assert updated_id != fork_id
            for moved_id in (benchmark_id, second_id):
                members = await client.get(
                    f"/custom-benchmarks/{moved_id}/tasks", headers=headers
                )
                assert members.status_code == 200, members.text
                assert [
                    item["task"]["task_id"] for item in members.json()["items"]
                ] == [updated_id]
            assert sorted(await _membership_wakes(factory, heard)) == sorted(
                [
                    _private_subject(benchmark_id, OWNER),
                    _private_subject(second_id, OWNER),
                    _private_subject(second_id, GRANTEE),
                ]
            ), "REPOINT_MEMBERSHIP_WAKE"


@pytest.mark.parametrize("change", ["delete", "downgrade"])
async def test_share_delete_or_downgrade_wakes_the_old_recipient(
    isolated_engine, change
):
    """A removed or downgraded edit grant wakes only its former editor."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    benchmark_id = await _seed_benchmark(factory, share_edit=True)
    app = _app(factory)
    shares = f"/custom-benchmarks/{benchmark_id}/shares"
    groups = f"/custom-benchmarks/{benchmark_id}/leaderboard/groups"

    async with _client(app) as client, _heard(isolated_engine) as heard:
        if change == "delete":
            changed = await client.delete(f"{shares}/{GRANTEE}", headers=as_user(OWNER))
        else:
            changed = await client.put(
                shares,
                headers=as_user(OWNER),
                json={"email": GRANTEE_EMAIL, "can_edit": False},
            )
        assert changed.status_code == 204, changed.text
        # A revoke narrows the grantee's stored list, which asks for their page keys.
        asked = [PAGE_KEY_WAKE] if change == "delete" else []
        assert sorted(await _sent(factory, heard)) == [
            _private_subject(benchmark_id, GRANTEE),
            *asked,
        ]

        still_readable = await client.get(groups, headers=as_user(GRANTEE))
        if change == "delete":
            assert still_readable.status_code == 404
        else:
            assert still_readable.status_code == 200, still_readable.text
            denied_edit = await client.put(
                groups,
                headers=as_user(GRANTEE),
                json={
                    "version": still_readable.json()["version"],
                    "groups": still_readable.json()["groups"],
                },
            )
            assert denied_edit.status_code == 404


async def test_rolled_back_real_model_save_sends_no_subject(isolated_engine):
    """The actual settings route cannot publish its queued subject before commit."""
    committed_factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    benchmark_id = await _seed_benchmark(committed_factory, share_edit=False)
    rejecting_factory = async_sessionmaker(
        isolated_engine,
        class_=_RejectingCommitSession,
        expire_on_commit=False,
        autoflush=False,
    )
    app = _app(rejecting_factory, reject_write_commits=True)
    path = f"/custom-benchmarks/{benchmark_id}/leaderboard/model-groups/settings"

    async with _client(app) as client, _heard(isolated_engine) as heard:
        before = await client.get(path, headers=as_user(OWNER))
        assert before.status_code == 200, before.text
        with pytest.raises(_CommitRejected):
            await client.put(
                path, headers=as_user(OWNER), json=_model_write(before.json())
            )
        assert await _sent(committed_factory, heard) == []

    normal_app = _app(committed_factory)
    async with _client(normal_app) as client:
        after = await client.get(path, headers=as_user(OWNER))
        assert after.status_code == 200, after.text
        assert after.json()["settings_id"] is None
