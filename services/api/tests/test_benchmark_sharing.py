"""Sharing grants stay scoped to a benchmark and distinguish read from edit."""

from datetime import UTC, datetime

import sqlalchemy as sa
from test_custom_benchmarks_api import BODY, OWNER, STRANGER, _benchmark_with_forks

from ge_api.db.tables import Identity, IdentityDeletion, User
from ge_api.testing import as_user
from ge_core.ports.identity import Role


async def test_share_view_edit_and_revoke(client, session, users) -> None:
    """A grant discovers members, gates writes, and disappears when revoked."""
    benchmark_id, tasks = await _benchmark_with_forks(session, client, 1)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="friend@example.com")
    )
    path = f"/custom-benchmarks/{benchmark_id}"
    assert (await client.get(path, headers=as_user(STRANGER))).status_code == 404
    grant = await client.put(
        f"{path}/shares",
        headers=as_user(OWNER),
        json={"email": "friend@example.com", "can_edit": False},
    )
    assert grant.status_code == 204, grant.text
    detail = await client.get(path, headers=as_user(STRANGER))
    assert detail.status_code == 200, detail.text
    assert detail.json()["can_edit"] is False
    assert detail.json()["can_share"] is False
    shared = await client.get(
        "/custom-benchmarks?shared=true", headers=as_user(STRANGER)
    )
    assert [row["benchmark_id"] for row in shared.json()["items"]] == [benchmark_id]
    members = await client.get(f"{path}/tasks", headers=as_user(STRANGER))
    assert [row["task"]["task_id"] for row in members.json()["items"]] == [
        str(tasks[0].task_id)
    ]
    assert (
        await client.patch(
            path, headers=as_user(STRANGER), json={**BODY, "name": "edited"}
        )
    ).status_code == 404
    assert (
        await client.get(f"{path}/shares", headers=as_user(STRANGER))
    ).status_code == 404
    grant = await client.put(
        f"{path}/shares",
        headers=as_user(OWNER),
        json={"email": "friend@example.com", "can_edit": True},
    )
    assert grant.status_code == 204, grant.text
    assert (
        await client.patch(
            path, headers=as_user(STRANGER), json={**BODY, "name": "edited"}
        )
    ).status_code == 200
    assert (
        await client.delete(f"{path}/shares/{OWNER}", headers=as_user(STRANGER))
    ).status_code == 404
    assert (
        await client.delete(f"{path}/shares/{STRANGER}", headers=as_user(OWNER))
    ).status_code == 204
    assert (await client.get(path, headers=as_user(STRANGER))).status_code == 404
    assert (
        await client.get("/custom-benchmarks?shared=true", headers=as_user(STRANGER))
    ).json()["items"] == []


async def test_shared_evaluations_exclude_owner_only_and_unrelated_runs(
    client, session, users
) -> None:
    """Share evaluation reads without granting control or exposing unrelated groups."""
    from test_custom_benchmark_rounds_api import _benchmark, _group, _trial

    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, trial = await _trial(session, group, tasks[0])
    await session.refresh(job, ["env"])
    other, other_tasks = await _benchmark(session, 1)
    other_group = await _group(session, other, other_tasks)
    other_job, other_trial = await _trial(session, other_group, other_tasks[0])
    from ge_api.db.tables import Task
    from ge_core.models.task import TaskVisibility

    await session.execute(
        sa.update(Task)
        .where(Task.task_id.in_([task.task_id for task in tasks + other_tasks]))
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="friend@example.com")
    )
    path = f"/custom-benchmarks/{benchmark.benchmark_id}"
    assert (
        await client.put(
            f"{path}/shares",
            headers=as_user(OWNER),
            json={"email": "friend@example.com"},
        )
    ).status_code == 204
    for route in [
        f"/run-groups/{group.group_id}",
        f"/trials/{trial.trial_id}",
        f"/jobs/{job.job_id}",
        f"{path}/rounds",
        f"{path}/leaderboard",
    ]:
        response = await client.get(route, headers=as_user(STRANGER))
        assert response.status_code == 200, (route, response.text)
    for route in [
        f"/run-groups/{other_group.group_id}",
        f"/trials/{other_trial.trial_id}",
        f"/jobs/{other_job.job_id}",
    ]:
        assert (
            await client.get(route, headers=as_user(STRANGER))
        ).status_code == 404, route
    assert (
        await client.post(f"/jobs/{job.job_id}/cancel", headers=as_user(STRANGER))
    ).status_code == 404
    assert (
        await client.post(
            f"/run-groups/{group.group_id}/cancel", headers=as_user(STRANGER)
        )
    ).status_code == 404
    from ge_api.db.tables import JobSubmission, RunGroup, Trial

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
    for route in [
        f"/run-groups/{group.group_id}",
        f"/trials/{trial.trial_id}",
        f"/jobs/{job.job_id}",
    ]:
        assert (
            await client.get(route, headers=as_user(STRANGER))
        ).status_code == 404, route


async def test_editor_saves_task_version_and_keeps_owner_and_membership(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """An editor saves into the shared benchmark without taking task ownership."""
    from test_private_versions import _edit, _fork, _save

    from ge_api.db.tables import Task

    fork = await _fork(session, client, bundle_storage, tmp_path, into=1)
    benchmark_id = fork["benchmarks"][0]
    task_id = fork["task"]["task_id"]
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="friend@example.com")
    )
    path = f"/custom-benchmarks/{benchmark_id}/shares"
    await client.put(path, headers=as_user(OWNER), json={"email": "friend@example.com"})
    assert (
        await client.post(f"/tasks/{task_id}/drafts", headers=as_user(STRANGER))
    ).status_code == 404
    await client.put(
        path,
        headers=as_user(OWNER),
        json={"email": "friend@example.com", "can_edit": True},
    )
    workspace = await client.get(
        f"/tasks/{task_id}/workspace", headers=as_user(STRANGER)
    )
    assert workspace.json()["can_save_private"] is True
    draft = await _edit(client, task_id, "Shared editor's change.\n", user=STRANGER)
    saved = await _save(client, draft, user=STRANGER)
    assert saved.status_code == 201, saved.text
    members = await client.get(
        f"/custom-benchmarks/{benchmark_id}/tasks", headers=as_user(STRANGER)
    )
    new_id = members.json()["items"][0]["task"]["task_id"]
    assert new_id != task_id
    assert (await session.get(Task, new_id)).contributor_id == OWNER
    await client.delete(f"{path}/{STRANGER}", headers=as_user(OWNER))
    assert (
        await client.get(f"/tasks/{new_id}/workspace", headers=as_user(STRANGER))
    ).status_code == 404


async def test_shared_report_reads_and_revocation(
    client, session, users, tmp_path
) -> None:
    """Saved analysis files follow a benchmark grant without granting publish rights."""
    from test_analyses_api import GZIP, _custom_run_group, _report

    group = await _custom_run_group(session, OWNER)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="friend@example.com")
    )
    grant_path = f"/custom-benchmarks/{group.custom_benchmark_id}/shares"
    grant = await client.put(
        grant_path, headers=as_user(OWNER), json={"email": "friend@example.com"}
    )
    assert grant.status_code == 204, grant.text
    report = _report(tmp_path / "report")
    published = await client.post(
        f"/analyses?group_id={group.group_id}&producer=run-analysis",
        content=report,
        headers={**as_user(OWNER), **GZIP},
    )
    assert published.status_code == 201, published.text
    detail_path = f"/analyses/{published.json()['analysis_id']}"
    for path in [
        detail_path,
        f"{detail_path}/files/content?path=SUMMARY.md",
        f"/analyses?group_id={group.group_id}",
    ]:
        response = await client.get(path, headers=as_user(STRANGER))
        assert response.status_code == 200, response.text
    refused = await client.post(
        f"/analyses?group_id={group.group_id}&producer=run-analysis",
        content=report,
        headers={**as_user(STRANGER), **GZIP},
    )
    assert refused.status_code == 404
    from ge_api.db.tables import Analysis

    await session.execute(
        sa.update(Analysis)
        .where(Analysis.analysis_id == published.json()["analysis_id"])
        .values(public_inputs=False)
    )
    await session.commit()
    assert (await client.get(detail_path, headers=as_user(STRANGER))).status_code == 404
    assert (await client.get(detail_path, headers=as_user(OWNER))).status_code == 200
    await client.delete(f"{grant_path}/{STRANGER}", headers=as_user(OWNER))
    assert (await client.get(detail_path, headers=as_user(STRANGER))).status_code == 404


async def test_missing_duplicate_or_inactive_email_cannot_receive_a_grant(
    client, session, users
) -> None:
    """An email never silently resolves to a different or inactive account."""
    benchmark_id, _ = await _benchmark_with_forks(session, client, 0)
    path = f"/custom-benchmarks/{benchmark_id}/shares"
    assert (
        await client.put(
            path, headers=as_user(OWNER), json={"email": "missing@example.com"}
        )
    ).status_code == 422
    await session.execute(
        sa.update(User)
        .where(User.user_id.in_([STRANGER, "dev-lab"]))
        .values(email="same@example.com")
    )
    assert (
        await client.put(
            path, headers=as_user(OWNER), json={"email": "same@example.com"}
        )
    ).status_code == 422
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="inactive@example.com", is_active=False)
    )
    assert (
        await client.put(
            path, headers=as_user(OWNER), json={"email": "inactive@example.com"}
        )
    ).status_code == 422
    assert (await client.get(path, headers=as_user(OWNER))).json() == []


async def test_grant_change_invalidates_cached_stream_access(
    client, session, users
) -> None:
    """Revocation removes a cached stream grant as well as the database grant."""
    from ge_api.services.trial_stream_auth_cache import trial_stream_authorization_cache

    benchmark_id, tasks = await _benchmark_with_forks(session, client, 1)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="friend@example.com")
    )
    path = f"/custom-benchmarks/{benchmark_id}/shares"
    await client.put(path, headers=as_user(OWNER), json={"email": "friend@example.com"})
    key = (STRANGER, tasks[0].task_id)

    async def allow() -> bool:
        """Represent the stream's pre-revocation authorization."""
        return True

    async def refuse() -> bool:
        """Represent its next database check after revocation."""
        return False

    assert await trial_stream_authorization_cache.authorize(key, allow)
    await client.delete(f"{path}/{STRANGER}", headers=as_user(OWNER))
    assert not await trial_stream_authorization_cache.authorize(key, refuse)


async def test_viewer_reads_saved_comparison_groups(client, session, users) -> None:
    """Comparison reads accept View while writes still require Edit."""
    benchmark_id, _ = await _benchmark_with_forks(session, client, 0)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="friend@example.com")
    )
    path = f"/custom-benchmarks/{benchmark_id}"
    assert (
        await client.put(
            f"{path}/shares",
            headers=as_user(OWNER),
            json={"email": "friend@example.com"},
        )
    ).status_code == 204
    for suffix in ["leaderboard/groups", "leaderboard/groups/summary"]:
        response = await client.get(f"{path}/{suffix}", headers=as_user(STRANGER))
        assert response.status_code == 200, response.text


async def test_editor_evaluations_appear_in_scores_and_sources(
    client, session, users
) -> None:
    """Scores include another submitter's ordinary runs on the same benchmark."""
    from test_custom_benchmark_rounds_api import _benchmark, _group, _trial

    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    group.submitted_by = STRANGER
    await _trial(session, group, tasks[0], submitted_by=STRANGER)
    await session.commit()
    path = f"/custom-benchmarks/{benchmark.benchmark_id}"
    scores = await client.get(f"{path}/rounds", headers=as_user(OWNER))
    assert scores.status_code == 200, scores.text
    assert [row["group_id"] for row in scores.json()["items"]] == [str(group.group_id)]
    settings = await client.get(f"{path}/leaderboard/settings", headers=as_user(OWNER))
    assert str(group.group_id) in settings.text


async def test_later_unapproved_generated_evidence_is_not_shared(
    client, session, users
) -> None:
    """Security approval is rechecked when evaluating a retained benchmark grant."""
    from test_custom_benchmark_rounds_api import _benchmark, _group, _trial

    from ge_api.db.tables import (
        Skill2EnvGeneration,
        Skill2EnvSource,
        Skill2EnvTaskOrigin,
        Task,
    )
    from ge_core.models.task import TaskVisibility

    benchmark, tasks = await _benchmark(session, 1)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="friend@example.com")
    )
    path = f"/custom-benchmarks/{benchmark.benchmark_id}"
    assert (
        await client.put(
            f"{path}/shares",
            headers=as_user(OWNER),
            json={"email": "friend@example.com"},
        )
    ).status_code == 204
    group = await _group(session, benchmark, tasks)
    job, trial = await _trial(session, group, tasks[0])
    source = Skill2EnvSource(
        owner_id=OWNER, manifest_digest=tasks[0].digest, snapshot={}
    )
    session.add(source)
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        source_id=source.source_id,
        owner_id=OWNER,
        idempotency_key=str(group.group_id),
        options={},
    )
    session.add(generation)
    await session.flush()
    session.add(
        Skill2EnvTaskOrigin(
            task_id=tasks[0].task_id,
            digest=tasks[0].digest,
            generation_id=generation.generation_id,
        )
    )
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == tasks[0].task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await session.commit()
    for route in [
        f"/run-groups/{group.group_id}",
        f"/jobs/{job.job_id}",
        f"/trials/{trial.trial_id}",
    ]:
        response = await client.get(route, headers=as_user(STRANGER))
        assert response.status_code == 404, (route, response.text)


async def test_share_candidates_offer_only_grantable_accounts(
    client, session, users
) -> None:
    """Candidates are the accounts a grant would accept, shown to share managers."""
    benchmark_id, _ = await _benchmark_with_forks(session, client, 1)
    session.add_all(
        [
            User(user_id="pal", role=Role.CONTRIBUTOR, email="pal@example.com"),
            User(user_id="twin", role=Role.CONTRIBUTOR, email="LAB@example.com"),
            User(user_id="ghost", role=Role.CONTRIBUTOR, email="ghost@example.com"),
        ]
    )
    await session.flush()
    # WorkOS deletion tombstones ghost's identity but leaves `is_active` set.
    session.add_all(
        [
            Identity(provider="workos", subject="ghost-sub", user_id="ghost"),
            IdentityDeletion(
                provider="workos",
                subject="ghost-sub",
                event_id="evt-ghost",
                deleted_at=datetime.now(UTC),
            ),
        ]
    )
    for user_id, email, active in [
        (OWNER, "owner@example.com", True),
        (STRANGER, "friend@example.com", True),
        ("dev-lab", "lab@example.com", True),
        ("dev-admin", "gone@example.com", False),
    ]:
        await session.execute(
            sa.update(User)
            .where(User.user_id == user_id)
            .values(email=email, is_active=active)
        )
    path = f"/custom-benchmarks/{benchmark_id}"

    async def emails() -> list[str]:
        """The owner's suggested emails for this benchmark, in returned order."""
        response = await client.get(f"{path}/share-candidates", headers=as_user(OWNER))
        assert response.status_code == 200, response.text
        return [row["email"] for row in response.json()]

    # No email (dev-dev), duplicate (lab/LAB), inactive, tombstoned and the owner are
    # left out.
    assert await emails() == ["friend@example.com", "pal@example.com"]
    tombstoned = await client.put(
        f"{path}/shares",
        headers=as_user(OWNER),
        json={"email": "ghost@example.com", "can_edit": False},
    )
    assert tombstoned.status_code == 422, tombstoned.text
    assert (
        await client.get(f"{path}/share-candidates", headers=as_user(STRANGER))
    ).status_code == 404
    grant = await client.put(
        f"{path}/shares",
        headers=as_user(OWNER),
        json={"email": "friend@example.com", "can_edit": True},
    )
    assert grant.status_code == 204, grant.text
    assert await emails() == ["pal@example.com"]
    assert (
        await client.get(f"{path}/share-candidates", headers=as_user(STRANGER))
    ).status_code == 404


async def _shared_fork(session, client, bundle_storage, tmp_path, *, can_edit: bool):
    """A fork in the owner's benchmark, shared with STRANGER at the given level."""
    from test_private_versions import _fork

    fork = await _fork(session, client, bundle_storage, tmp_path, into=1)
    benchmark_id = fork["benchmarks"][0]
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="friend@example.com")
    )
    grant = await client.put(
        f"/custom-benchmarks/{benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": "friend@example.com", "can_edit": can_edit},
    )
    assert grant.status_code == 204, grant.text
    return benchmark_id, fork["task"]["task_id"]


async def test_view_grant_reads_member_task_page_routes(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """A View grantee reads a member's detail, workspace, tree and a file;
    a stranger and a revoked grantee get 404."""
    benchmark_id, task_id = await _shared_fork(
        session, client, bundle_storage, tmp_path, can_edit=False
    )
    tree = await client.get(f"/tasks/{task_id}/tree", headers=as_user(STRANGER))
    assert tree.status_code == 200, tree.text
    path = next(row["path"] for row in tree.json()["entries"] if not row["directory"])
    routes = [
        f"/tasks/{task_id}",
        f"/tasks/{task_id}/workspace",
        f"/tasks/{task_id}/tree",
        f"/tasks/{task_id}/file?path={path}",
    ]
    for route in routes:
        response = await client.get(route, headers=as_user(STRANGER))
        assert response.status_code == 200, (route, response.text)
        assert (await client.get(route, headers=as_user("dev-lab"))).status_code == 404
    await client.delete(
        f"/custom-benchmarks/{benchmark_id}/shares/{STRANGER}", headers=as_user(OWNER)
    )
    for route in routes:
        response = await client.get(route, headers=as_user(STRANGER))
        assert response.status_code == 404, route


async def test_member_rows_say_who_may_run_them(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """Member reads carry `can_run`: true for the owner and an Edit grantee,
    false for a View grantee."""
    benchmark_id, _ = await _shared_fork(
        session, client, bundle_storage, tmp_path, can_edit=False
    )
    path = f"/custom-benchmarks/{benchmark_id}/tasks"

    async def can_run(user: str) -> bool:
        """The first member's `can_run` as *user* reads it."""
        response = await client.get(path, headers=as_user(user))
        assert response.status_code == 200, response.text
        return response.json()["items"][0]["can_run"]

    assert await can_run(OWNER) is True
    assert await can_run(STRANGER) is False
    await client.put(
        f"/custom-benchmarks/{benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": "friend@example.com", "can_edit": True},
    )
    assert await can_run(STRANGER) is True
