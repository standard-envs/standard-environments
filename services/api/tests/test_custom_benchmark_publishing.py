"""An admin's publish opens a custom benchmark to every signed-in account: read, run
and fork, never edit; the owner's own changes wait for an admin."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_custom_benchmarks_api import (
    BODY,
    OWNER,
    STRANGER,
    _benchmark_with_forks,
    _create,
    _forks,
    _versions,
)

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    LeaderboardModelSettings,
    PublicBenchmark,
    PublicBenchmarkPart,
    RunGroup,
    Trial,
)
from ge_api.profile_schemas import ProfileWrite
from ge_api.routers.custom_benchmarks import benchmark_fields
from ge_api.schemas import CustomBenchmarkWrite
from ge_api.services.analyze_rebuild import REBUILD_KEY
from ge_api.services.benchmark_publishing import set_listed
from ge_api.services.custom_benchmarks import (
    PUBLISHED_LOCKED,
    CustomBenchmarkNotFound,
    append_forks,
    update_custom_benchmark,
)
from ge_api.services.profile import save_profile
from ge_api.services.public_benchmarks import refresh_listed
from ge_api.testing import as_user, worker_sessions
from ge_core.ports.identity import Principal, Role

ADMIN = "dev-admin"
LAB = "dev-lab"


async def _publish(client, benchmark_id, *, user=ADMIN, published=True):
    """Publish or unpublish over the API and return the response."""
    action = "publish" if published else "unpublish"
    return await client.post(
        f"/custom-benchmarks/{benchmark_id}/{action}", headers=as_user(user)
    )


async def test_only_an_admin_publishes_and_unpublishes(client, session, users) -> None:
    """The owner cannot publish their own benchmark yet; an admin can, and the
    response records when and that it may be undone."""
    benchmark_id, _ = await _benchmark_with_forks(session, client, 1)

    assert (await _publish(client, benchmark_id, user=OWNER)).status_code == 403
    published = await _publish(client, benchmark_id)
    assert published.status_code == 200, published.text
    assert published.json()["visibility"] == "public"
    assert published.json()["published_at"] is not None
    assert published.json()["can_publish"] is True
    row = await session.get(CustomBenchmark, benchmark_id, populate_existing=True)
    assert row.published_by == ADMIN

    assert (await _publish(client, benchmark_id)).status_code == 200
    again = await session.get(CustomBenchmark, benchmark_id, populate_existing=True)
    assert again.published_at == row.published_at

    assert (
        await _publish(client, benchmark_id, user=OWNER, published=False)
    ).status_code == 403
    private = await _publish(client, benchmark_id, published=False)
    assert private.status_code == 200, private.text
    assert private.json()["visibility"] == "private"
    assert private.json()["published_at"] is None


async def test_a_published_benchmark_opens_to_every_signed_in_account(
    client, session, users
) -> None:
    """A stranger reads the benchmark, its members and their task pages, finds it
    under Community but not Shared with me, and loses all of it on unpublish."""
    benchmark_id, forks = await _benchmark_with_forks(session, client, 2)
    path = f"/custom-benchmarks/{benchmark_id}"
    task_path = f"/tasks/{forks[0].task_id}"
    assert (await client.get(path, headers=as_user(STRANGER))).status_code == 404
    assert (await client.get(task_path, headers=as_user(STRANGER))).status_code == 404

    assert (await _publish(client, benchmark_id)).status_code == 200

    detail = await client.get(path, headers=as_user(STRANGER))
    assert detail.status_code == 200, detail.text
    assert detail.json()["owner_name"] == "Dev Contributor"
    assert detail.json()["can_launch"] is True
    assert detail.json()["can_edit"] is False
    assert detail.json()["can_publish"] is False
    members = await client.get(f"{path}/tasks", headers=as_user(STRANGER))
    assert [row["task"]["task_id"] for row in members.json()["items"]] == [
        str(task.task_id) for task in forks
    ]
    assert all(row["can_run"] for row in members.json()["items"])
    assert (await client.get(task_path, headers=as_user(STRANGER))).status_code == 200
    community = await client.get(
        "/custom-benchmarks?public=true", headers=as_user(STRANGER)
    )
    assert [row["benchmark_id"] for row in community.json()["items"]] == [benchmark_id]
    assert community.json()["items"][0]["task_count"] == 2
    shared = await client.get(
        "/custom-benchmarks?shared=true", headers=as_user(STRANGER)
    )
    assert shared.json()["items"] == []

    assert (await _publish(client, benchmark_id, published=False)).status_code == 200
    assert (await client.get(path, headers=as_user(STRANGER))).status_code == 404
    assert (await client.get(task_path, headers=as_user(STRANGER))).status_code == 404
    assert (
        await client.get("/custom-benchmarks?public=true", headers=as_user(STRANGER))
    ).json()["items"] == []


async def test_community_list_filters_and_refuses_mixed_scopes(
    client, session, users
) -> None:
    """The Community list matches text and taxonomy keys, skips archived ones, and
    shared plus public in one request is a 422."""
    first, _ = await _benchmark_with_forks(session, client, 1)
    second = (
        await client.post(
            "/custom-benchmarks",
            json={**BODY, "name": "Maths drills", "domain_keys": ["mathematics"]},
            headers=as_user(OWNER),
        )
    ).json()["benchmark_id"]
    for benchmark_id in (first, second):
        assert (await _publish(client, benchmark_id)).status_code == 200

    async def listed(query: str) -> list[str]:
        """Benchmark ids the Community list returns for *query*."""
        response = await client.get(
            f"/custom-benchmarks?public=true&{query}", headers=as_user(STRANGER)
        )
        assert response.status_code == 200, response.text
        return [row["benchmark_id"] for row in response.json()["items"]]

    assert await listed("") == [second, first]
    assert await listed("q=drills") == [second]
    assert await listed("domain=business_operations") == [first]
    assert await listed("capability=coding_software_maintenance") == [second, first]
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == second)
        .values(archived_at=datetime.now(UTC))
    )
    assert await listed("") == [first]
    mixed = await client.get(
        "/custom-benchmarks?public=true&shared=true", headers=as_user(STRANGER)
    )
    assert mixed.status_code == 422


async def test_published_runs_open_but_owner_only_groups_stay_private(
    client, session, users
) -> None:
    """A stranger reads a published benchmark's ordinary groups, trials, jobs, scores
    and leaderboard; an owner-only group stays its submitter's."""
    from test_custom_benchmark_rounds_api import _benchmark, _group, _trial

    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, trial = await _trial(session, group, tasks[0])
    path = f"/custom-benchmarks/{benchmark.benchmark_id}"
    routes = [
        f"/run-groups/{group.group_id}",
        f"/trials/{trial.trial_id}",
        f"/jobs/{job.job_id}",
        f"{path}/rounds",
        f"{path}/leaderboard",
    ]
    assert (await client.get(routes[0], headers=as_user(STRANGER))).status_code == 404

    assert (await _publish(client, benchmark.benchmark_id)).status_code == 200
    for route in routes:
        response = await client.get(route, headers=as_user(STRANGER))
        assert response.status_code == 200, (route, response.text)
    assert (
        await client.post(
            f"/run-groups/{group.group_id}/cancel", headers=as_user(STRANGER)
        )
    ).status_code == 404

    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id == group.group_id)
        .values(owner_only=True)
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(harbor_job_config={"owner_only": True})
    )
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == trial.trial_id).values(owner_only=True)
    )
    for route in routes[:3]:
        assert (
            await client.get(route, headers=as_user(STRANGER))
        ).status_code == 404, route


async def test_the_owner_cannot_change_a_published_benchmark_but_an_admin_can(
    client, session, users
) -> None:
    """Fields, members and archive refuse the owner with a 409 while published; an
    admin's edit goes through, and unpublishing gives the owner the benchmark back."""
    benchmark_id, forks = await _benchmark_with_forks(session, client, 2)
    more = await _forks(session, OWNER, 1)
    path = f"/custom-benchmarks/{benchmark_id}"
    assert (await _publish(client, benchmark_id)).status_code == 200
    owner_view = await client.get(path, headers=as_user(OWNER))
    assert owner_view.json()["locked"] is True

    ids = [str(task.task_id) for task in forks]
    refused = [
        await client.patch(
            path, json={**BODY, "name": "renamed"}, headers=as_user(OWNER)
        ),
        await client.put(
            f"{path}/tasks",
            json={"task_ids": ids[:1], "expected_task_ids": ids},
            headers=as_user(OWNER),
        ),
        await client.post(
            f"{path}/tasks/append",
            json={"tasks": _versions(more)},
            headers=as_user(OWNER),
        ),
        await client.post(f"{path}/archive", headers=as_user(OWNER)),
    ]
    refused.append(await client.post(f"{path}/delete/preview", headers=as_user(OWNER)))
    for response in refused:
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == PUBLISHED_LOCKED

    renamed = await client.patch(
        path, json={**BODY, "name": "renamed"}, headers=as_user(ADMIN)
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["locked"] is False

    assert (await _publish(client, benchmark_id, published=False)).status_code == 200
    edited = await client.patch(
        path, json={**BODY, "name": "mine again"}, headers=as_user(OWNER)
    )
    assert edited.status_code == 200, edited.text


async def test_publish_refuses_an_archived_benchmark(client, session, users) -> None:
    """An archived benchmark cannot be published (409) and stays private."""
    benchmark_id, _ = await _benchmark_with_forks(session, client, 1)
    assert (
        await client.post(
            f"/custom-benchmarks/{benchmark_id}/archive", headers=as_user(OWNER)
        )
    ).status_code == 200
    refused = await _publish(client, benchmark_id)
    assert refused.status_code == 409, refused.text
    row = await session.get(CustomBenchmark, benchmark_id, populate_existing=True)
    assert row.visibility == "private"


#: The refusal a share, a publish or a published append gives an unapproved member.
UNAPPROVED = "Generated tasks require security approval before sharing this benchmark."


async def _awaiting_review(session, task, job) -> None:
    """Record *task* as a generated version whose security review has not passed."""
    from test_benchmark_sharing_generated import (
        Skill2EnvGeneration,
        Skill2EnvSource,
        Skill2EnvTaskOrigin,
    )

    source = Skill2EnvSource(owner_id=OWNER, manifest_digest=task.digest, snapshot={})
    session.add(source)
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        source_id=source.source_id,
        owner_id=OWNER,
        idempotency_key=str(task.task_id),
        options={},
    )
    session.add(generation)
    await session.flush()
    session.add(
        Skill2EnvTaskOrigin(
            task_id=task.task_id,
            digest=task.digest,
            generation_id=generation.generation_id,
        )
    )
    await session.flush()


async def test_publish_refuses_an_unapproved_generated_member(
    client, session, users
) -> None:
    """A generated member awaiting security review refuses the publish with the
    message a share gets, and nothing becomes readable."""
    from test_custom_benchmark_rounds_api import _benchmark, _group, _trial

    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, _ = await _trial(session, group, tasks[0])
    await _awaiting_review(session, tasks[0], job)

    refused = await _publish(client, benchmark.benchmark_id)
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == UNAPPROVED
    assert (
        await client.get(
            f"/custom-benchmarks/{benchmark.benchmark_id}", headers=as_user(STRANGER)
        )
    ).status_code == 404


@pytest.mark.parametrize("actor", [STRANGER, LAB])
async def test_any_signed_in_account_runs_a_published_benchmark(
    client, session, users, actor
) -> None:
    """A published benchmark launches for any signed-in account, as a Library
    benchmark does; unpublished, the same launch is not found."""
    from run_groups_api_support import _benchmark, _request

    from ge_api.db.tables import CustomBenchmarkTask
    from ge_core.models.task import TaskVisibility

    dataset_id, tasks = await _benchmark(session, count=1)
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name="Community run",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    tasks[0].contributor_id = OWNER
    tasks[0].visibility = TaskVisibility.PRIVATE
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=0,
            task_id=tasks[0].task_id,
            task_digest=tasks[0].digest,
        )
    )
    await session.flush()
    body = _request(dataset_id, tasks, key=f"community-{actor}")
    body.pop("dataset_id")
    body["custom_benchmark_id"] = str(benchmark.benchmark_id)

    hidden = await client.post("/run-groups", json=body, headers=as_user(actor))
    assert hidden.status_code == 404, hidden.text
    assert (await _publish(client, benchmark.benchmark_id)).status_code == 200
    launched = await client.post("/run-groups", json=body, headers=as_user(actor))
    assert launched.status_code == 202, launched.text


async def test_any_signed_in_account_forks_a_published_member(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A private member of a published benchmark forks for a stranger, landing
    private under the stranger's own org."""
    from test_benchmark_sharing_forks import _shared_parent
    from test_forks_api import _fork

    from ge_api.db.tables import CustomBenchmarkTask
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare

    parent = await _shared_parent(session, bundle_storage, tmp_path)
    await session.execute(
        sa.delete(CustomBenchmarkShare).where(CustomBenchmarkShare.user_id == STRANGER)
    )
    benchmark_id = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == parent.task_id
        )
    )
    assert (await _fork(client, [parent.task_id], user=STRANGER)).status_code == 404

    assert (await _publish(client, benchmark_id)).status_code == 200
    forked = await _fork(client, [parent.task_id], user=STRANGER)
    assert forked.status_code == 201, forked.text
    assert forked.json()["forks"][0]["visibility"] == "private"


async def test_a_signed_out_caller_still_sees_nothing(client, session, users) -> None:
    """Publishing serves signed-in accounts only: a visitor's reads stay refused."""
    benchmark_id, forks = await _benchmark_with_forks(session, client, 1)
    assert (await _publish(client, benchmark_id)).status_code == 200
    for route in (
        "/custom-benchmarks?public=true",
        f"/custom-benchmarks/{benchmark_id}",
        f"/tasks/{forks[0].task_id}",
    ):
        # A header naming nobody is a visitor; no header is the dev default user.
        visitor = await client.get(route, headers=as_user("nobody-at-all"))
        assert visitor.status_code == 401, route


@pytest.mark.parametrize("route", ["forks", "authoring"])
async def test_a_fork_from_community_leaves_launches_unblocked(
    route, isolated_engine, bundle_storage, tmp_path
) -> None:
    """A stranger's fork, by either route, share-locks the published benchmark: a
    launch's share lock still goes through, and unpublish waits for the commit."""
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_benchmark_sharing_authoring_locks import _seed

    from ge_api.db.tables import User
    from ge_api.services.authoring import create_or_resume_fork_draft
    from ge_api.services.forks import fork_for_user
    from ge_core.ports.identity import Principal, Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, _, benchmark_id, task_id, _ = await _seed(
        factory, bundle_storage, tmp_path / "source"
    )
    stranger = Principal(user_id="community-reader", role=Role.CONTRIBUTOR)
    async with factory() as db:
        db.add(User(user_id=stranger.user_id, role=stranger.role))
        row = await db.get(CustomBenchmark, benchmark_id)
        row.visibility, row.published_at = "public", datetime.now(UTC)
        await db.commit()

    def row_lock(strength: str) -> sa.TextClause:
        return sa.text(
            "SELECT 1 FROM custom_benchmarks WHERE benchmark_id = :id "
            f"FOR {strength} NOWAIT"
        ).bindparams(id=benchmark_id)

    async with factory() as forker, factory() as launcher, factory() as publisher:
        try:
            if route == "forks":
                await fork_for_user(forker, bundle_storage, stranger, [task_id])
            else:
                await create_or_resume_fork_draft(
                    forker, bundle_storage, stranger, task_id, name="community-copy"
                )
            # The fork's own lock refuses the unpublish; the launch then shares it.
            with pytest.raises(DBAPIError, match="could not obtain lock"):
                await publisher.execute(row_lock("UPDATE"))
            await launcher.execute(row_lock("SHARE"))
        finally:
            await forker.rollback()
            await launcher.rollback()
            await publisher.rollback()


async def test_archiving_a_published_benchmark_closes_it_to_strangers(
    client, session, users
) -> None:
    """An admin's archive takes the benchmark, its tasks and its launches away from
    every reader but the owner and admins, though it stays published."""
    benchmark_id, forks = await _benchmark_with_forks(session, client, 1)
    path = f"/custom-benchmarks/{benchmark_id}"
    task_path = f"/tasks/{forks[0].task_id}"
    assert (await _publish(client, benchmark_id)).status_code == 200
    assert (await client.get(task_path, headers=as_user(STRANGER))).status_code == 200

    archived = await client.post(f"{path}/archive", headers=as_user(ADMIN))
    assert archived.status_code == 200, archived.text

    for route in (path, task_path):
        assert (
            await client.get(route, headers=as_user(STRANGER))
        ).status_code == 404, route
    assert (await client.get(path, headers=as_user(OWNER))).status_code == 200
    assert (await client.get(path, headers=as_user(ADMIN))).json()["can_publish"]


@pytest.mark.parametrize("close", ["archive", "delete"])
async def test_closing_a_published_benchmark_clears_cached_stream_grants(
    close, client, session, users, monkeypatch
) -> None:
    """An archive or delete closes a publication to every reader, so it clears every
    account's cached trial-stream grants, as publish and unpublish do."""
    from test_custom_benchmark_rounds_api import _benchmark

    from ge_api.services import benchmark_deletion, custom_benchmarks

    benchmark, _ = await _benchmark(session, 1)
    path = f"/custom-benchmarks/{benchmark.benchmark_id}"
    assert (await _publish(client, benchmark.benchmark_id)).status_code == 200
    cleared: list[bool] = []

    async def record(_session) -> None:
        """Count each clear of every account's grants."""
        cleared.append(True)

    for module in (custom_benchmarks, benchmark_deletion):
        monkeypatch.setattr(
            module, "invalidate_all_share_authorization", record, raising=False
        )
    if close == "archive":
        closed = await client.post(f"{path}/archive", headers=as_user(ADMIN))
    else:
        preview = await client.post(f"{path}/delete/preview", headers=as_user(ADMIN))
        closed = await client.post(
            f"{path}/delete",
            json={"preview_token": preview.json()["preview_token"]},
            headers=as_user(ADMIN),
        )
    assert closed.status_code == 200, closed.text
    assert cleared == [True]


async def test_the_owner_cannot_delete_a_member_task_of_a_published_benchmark(
    client, session, users
) -> None:
    """Deleting a member task would shrink the published benchmark, so it waits for
    an admin to unpublish, like every other member change."""
    benchmark_id, forks = await _benchmark_with_forks(session, client, 1)
    preview = f"/tasks/{forks[0].task_id}/delete/preview"
    assert (await _publish(client, benchmark_id)).status_code == 200

    refused = await client.post(preview, headers=as_user(OWNER))
    assert refused.status_code == 409, refused.text
    assert "1 published benchmark" in refused.json()["detail"]

    assert (await _publish(client, benchmark_id, published=False)).status_code == 200
    assert (await client.post(preview, headers=as_user(OWNER))).status_code == 200


async def test_an_admin_deletes_a_member_task_of_their_published_benchmark(
    client, session, users
) -> None:
    """Admins make every change to a published benchmark, so deleting their own member
    task needs no unpublish first."""
    created = await _create(client, user=ADMIN)
    benchmark = await session.get(CustomBenchmark, created["benchmark_id"])
    forks = await _forks(session, ADMIN, 1)
    await append_forks(session, benchmark, forks)
    assert (await _publish(client, created["benchmark_id"])).status_code == 200

    preview = await client.post(
        f"/tasks/{forks[0].task_id}/delete/preview", headers=as_user(ADMIN)
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["benchmark_count"] == 1


async def test_an_admin_append_keeps_unapproved_members_out_of_a_published_benchmark(
    client, session, users
) -> None:
    """Publish admits only approved members, so an admin cannot append a generated
    version awaiting review afterwards; readers would never see or run it."""
    from test_custom_benchmark_rounds_api import _benchmark, _group, _trial

    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, _ = await _trial(session, group, tasks[0])
    (generated,) = await _forks(session, OWNER, 1)
    await _awaiting_review(session, generated, job)
    assert (await _publish(client, benchmark.benchmark_id)).status_code == 200

    refused = await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/tasks/append",
        json={"tasks": _versions([generated])},
        headers=as_user(ADMIN),
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == UNAPPROVED
    members = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
    )
    assert members == 1


async def test_a_lab_accounts_edit_grant_offers_no_launcher(
    client, session, users
) -> None:
    """A lab role's Edit grant does not take effect, so its read offers no launcher, as
    before publishing existed; a publish opens one."""
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare

    benchmark_id, _ = await _benchmark_with_forks(session, client, 1)
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark_id, user_id=LAB, granted_by=OWNER, can_edit=True
        )
    )
    await session.flush()
    path = f"/custom-benchmarks/{benchmark_id}"

    read = await client.get(path, headers=as_user(LAB))
    assert read.status_code == 200, read.text
    assert read.json()["can_launch"] is False
    assert (await _publish(client, benchmark_id)).status_code == 200
    assert (await client.get(path, headers=as_user(LAB))).json()["can_launch"] is True


async def test_the_owners_create_response_says_it_may_launch(client, users) -> None:
    """The response to a create carries the owner's launch right, as a read does."""
    created = await client.post("/custom-benchmarks", json=BODY, headers=as_user(OWNER))
    assert created.status_code == 201, created.text
    assert created.json()["can_launch"] is True


async def _published_setup(session, client) -> str:
    """A published benchmark with a saved model setup."""
    benchmark_id, _ = await _benchmark_with_forks(session, client, 1)
    await _publish(client, benchmark_id)
    session.add(
        LeaderboardModelSettings(
            custom_benchmark_id=benchmark_id,
            kind="benchmark",
            created_by=OWNER,
            definition={"task_ids": [], "task_families": {}},
        )
    )
    await session.flush()
    return benchmark_id


async def _list(client, benchmark_id, *, user=ADMIN, listed=True):
    """List or unlist over the API and return the response."""
    action = "list" if listed else "unlist"
    return await client.post(
        f"/custom-benchmarks/{benchmark_id}/{action}", headers=as_user(user)
    )


async def _counts(session) -> tuple[int, int]:
    """How many listings and stored documents exist."""
    listings = await session.scalar(
        sa.select(sa.func.count()).select_from(PublicBenchmark)
    )
    parts = await session.scalar(
        sa.select(sa.func.count()).select_from(PublicBenchmarkPart)
    )
    return listings, parts


async def test_an_admin_lists_a_published_benchmark_and_a_pass_fills_it(
    client, session, users
) -> None:
    """Listing asks a rebuild, so the first documents arrive with nobody viewing."""
    benchmark_id = await _published_setup(session, client)
    listed = await _list(client, benchmark_id)
    assert listed.status_code == 200, listed.text
    assert listed.json()["listed_at"] is not None
    assert listed.json()["listing_refreshed_at"] is None

    await refresh_listed(worker_sessions(session), UUID(str(benchmark_id)))
    assert (await _counts(session))[1] >= 3
    read = await client.get(
        f"/custom-benchmarks/{benchmark_id}", headers=as_user(ADMIN)
    )
    assert read.json()["listing_refreshed_at"] is not None


async def test_listing_asks_for_a_rebuild_so_nobody_has_to_view_it(
    client, session, users
) -> None:
    """The first documents arrive from a worker pass, once the listing commits."""
    benchmark_id = UUID(str(await _published_setup(session, client)))
    session.sync_session.info.pop(REBUILD_KEY, None)
    await set_listed(
        session, Principal(user_id=ADMIN, role=Role.ADMIN), benchmark_id, listed=True
    )
    assert session.sync_session.info[REBUILD_KEY] == {("benchmark", benchmark_id)}


async def test_listing_it_again_changes_nothing(client, session, users) -> None:
    """Asking for the state it already has is not an error."""
    benchmark_id = await _published_setup(session, client)
    first = (await _list(client, benchmark_id)).json()
    second = await _list(client, benchmark_id)
    assert second.status_code == 200, second.text
    assert second.json()["listed_at"] == first["listed_at"]


async def test_listing_it_again_asks_for_another_pass(client, session, users) -> None:
    """A press after a failed refresh repairs the page without taking it down."""
    benchmark_id = UUID(str(await _published_setup(session, client)))
    await _list(client, benchmark_id)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await set_listed(
        session, Principal(user_id=ADMIN, role=Role.ADMIN), benchmark_id, listed=True
    )
    assert session.sync_session.info[REBUILD_KEY] == {("benchmark", benchmark_id)}


async def test_renaming_a_listed_benchmark_asks_for_a_pass(
    client, session, users
) -> None:
    """The card and leaderboard show the name, which no score change rewrites; an
    unlisted rename asks nothing."""
    benchmark_id = UUID(str(await _published_setup(session, client)))
    admin = Principal(user_id=ADMIN, role=Role.ADMIN)

    async def rename(name: str) -> None:
        """Save the fields under *name*, as the PATCH route does before it commits."""
        body = CustomBenchmarkWrite(**{**BODY, "name": name})
        await update_custom_benchmark(
            session, admin, benchmark_id, benchmark_fields(body)
        )

    session.sync_session.info.pop(REBUILD_KEY, None)
    await rename("renamed")
    assert not session.sync_session.info.get(REBUILD_KEY)
    await set_listed(session, admin, benchmark_id, listed=True)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await rename("renamed again")
    assert session.sync_session.info[REBUILD_KEY] == {("benchmark", benchmark_id)}


async def test_an_owner_renaming_themselves_asks_for_their_listings_pass(
    client, session, users
) -> None:
    """The card shows its owner's name, which a profile save changes."""
    benchmark_id = UUID(str(await _published_setup(session, client)))
    await set_listed(
        session, Principal(user_id=ADMIN, role=Role.ADMIN), benchmark_id, listed=True
    )
    session.sync_session.info.pop(REBUILD_KEY, None)
    await save_profile(
        session, OWNER, ProfileWrite(first_name="Ada", last_name="Lovelace")
    )
    assert session.sync_session.info[REBUILD_KEY] == {("benchmark", benchmark_id)}


async def test_only_an_admin_lists(client, session, users) -> None:
    """The route refuses a non-admin; the service answers as `set_published` does."""
    benchmark_id = await _published_setup(session, client)
    assert (await _list(client, benchmark_id, user=OWNER)).status_code == 403
    with pytest.raises(CustomBenchmarkNotFound):
        await set_listed(
            session,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            UUID(str(benchmark_id)),
            listed=True,
        )
    assert await _counts(session) == (0, 0)


async def test_a_private_benchmark_cannot_be_listed(client, session, users) -> None:
    """Listing follows publishing, never replaces it."""
    benchmark_id, _ = await _benchmark_with_forks(session, client, 1)
    refused = await _list(client, benchmark_id)
    assert refused.status_code == 409, refused.text
    assert await _counts(session) == (0, 0)


async def test_a_benchmark_with_no_saved_setup_cannot_be_listed(
    client, session, users
) -> None:
    """The leaderboard comes from the saved setup, so one must exist."""
    benchmark_id, _ = await _benchmark_with_forks(session, client, 1)
    await _publish(client, benchmark_id)
    refused = await _list(client, benchmark_id)
    assert refused.status_code == 409, refused.text
    assert "model group" in refused.json()["detail"]


async def test_a_second_benchmark_lists_beside_the_first(
    client, session, users
) -> None:
    """Any number can be listed, and each gets its own card."""
    first = await _published_setup(session, client)
    benchmark = await session.get(CustomBenchmark, first)
    benchmark.name = "RandomBench"
    await session.flush()
    second = await _published_setup(session, client)
    await _list(client, first)
    listed = await _list(client, second)
    assert listed.status_code == 200, listed.text
    assert (await _counts(session))[0] == 2


async def test_unlisting_removes_the_listing_and_its_documents(
    client, session, users
) -> None:
    """An open page loses the rows the moment the listing goes."""
    benchmark_id = await _published_setup(session, client)
    await _list(client, benchmark_id)
    await refresh_listed(worker_sessions(session), UUID(str(benchmark_id)))
    unlisted = await _list(client, benchmark_id, listed=False)
    assert unlisted.status_code == 200, unlisted.text
    assert unlisted.json()["listed_at"] is None
    assert await _counts(session) == (0, 0)


async def test_unpublishing_takes_it_off_the_public_site(
    client, session, users
) -> None:
    """Closing the benchmark closes the listing in the same transaction."""
    benchmark_id = await _published_setup(session, client)
    await _list(client, benchmark_id)
    await refresh_listed(worker_sessions(session), UUID(str(benchmark_id)))
    assert (await _publish(client, benchmark_id, published=False)).status_code == 200
    assert await _counts(session) == (0, 0)
    assert (await _publish(client, benchmark_id)).status_code == 200
    assert await _counts(session) == (0, 0)


async def test_archiving_takes_it_off_and_it_cannot_return_archived(
    client, session, users
) -> None:
    """An archived benchmark is closed to every reader, and cannot be listed."""
    benchmark_id = await _published_setup(session, client)
    await _list(client, benchmark_id)
    await refresh_listed(worker_sessions(session), UUID(str(benchmark_id)))
    archived = await client.post(
        f"/custom-benchmarks/{benchmark_id}/archive", headers=as_user(ADMIN)
    )
    assert archived.status_code == 200, archived.text
    assert await _counts(session) == (0, 0)
    assert (await _list(client, benchmark_id)).status_code == 409
