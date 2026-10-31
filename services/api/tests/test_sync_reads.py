"""Zero's permission endpoint answers from the application's read policies and writes
nothing."""

import asyncio
from dataclasses import replace
from uuid import UUID, uuid4

import jwt
import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from test_campaign_cells import _campaign

from ge_api.db.tables import Campaign, Task, User
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import (
    READ_KINDS,
    TOKEN_AUDIENCE,
    TOKEN_ISSUER,
    ReadKind,
    SyncResource,
    readable_resources,
)
from ge_api.settings import ApiSettings
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

KEY = "sync-read-test-key-that-is-at-least-32-bytes"


@pytest.fixture
async def sync_enabled(api_app, session):
    """Enable dedicated replica tokens with live database identity resolution."""
    api_app.state.api_settings = ApiSettings(
        zero_enabled=True, zero_signing_secret=SecretStr(KEY)
    )
    original = api_app.state.services.identity

    class LiveIdentity:
        """Use fixture authentication but re-resolve background callers from SQL."""

        async def authenticate(self, headers):
            """Preserve ordinary test request identities."""
            return await original.authenticate(headers)

        async def principal_for(self, user_id):
            """Read changed roles and account tombstones in the current transaction."""
            return await DatabasePrincipalRepository.read_principal(session, user_id)

    api_app.state.services = replace(api_app.state.services, identity=LiveIdentity())


async def _token(client, user_id="dev-contributor"):
    """Mint the same dedicated token the browser receives."""
    response = await client.post("/sync/token", headers=as_user(user_id))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()["token"]


async def test_zero_disabled_by_default(client, users):
    """An unconfigured deployment exposes no replica credential."""
    response = await client.post("/sync/token", headers=as_user("dev-contributor"))
    assert response.status_code == 503


async def test_token_has_only_scoped_identity(client, users, sync_enabled):
    """No original token, role snapshot, or provider credentials enter Zero."""
    token = await _token(client)
    claims = jwt.decode(
        token, KEY, algorithms=["HS256"], audience=TOKEN_AUDIENCE, issuer=TOKEN_ISSUER
    )
    assert set(claims) == {"sub", "aud", "iss", "iat", "exp", "jti"}
    assert claims["exp"] - claims["iat"] == 300
    rejected = await client.get("/tasks", headers={"authorization": f"Bearer {token}"})
    assert rejected.status_code == 401


async def test_the_answer_follows_privacy_and_role_changes_with_nothing_stored(
    client, session, users, sync_enabled
):
    """A role change takes a private task out of the next answer, and the endpoint
    keeps no grant, counter or document anywhere."""
    task = Task(
        org="sync-test",
        name="private",
        version=1,
        digest="sha256:" + "d" * 64,
        contributor_id="dev-contributor",
        title="Private",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()
    token = await _token(client, "dev-admin")
    headers = {"authorization": f"Bearer {token}"}
    request = {
        "resources": [
            {"kind": "task", "id": str(task.task_id)},
            {"kind": "task", "id": str(uuid4())},
        ]
    }
    response = await client.post("/sync/authorize", headers=headers, json=request)
    assert response.status_code == 200, response.text
    assert response.json()["allowed"] == [request["resources"][0]]
    assert set(response.json()) == {"user_id", "allowed", "pages"}
    await session.execute(
        sa.update(User).where(User.user_id == "dev-admin").values(role="contributor")
    )
    response = await client.post("/sync/authorize", headers=headers, json=request)
    assert response.json()["allowed"] == []
    tables = set(
        await session.scalars(
            sa.text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema()"
            )
        )
    )
    assert not tables & {
        "sync_read_grants",
        "sync_authorization_epoch",
        "comparison_reads",
        "comparison_source_versions",
    }


async def test_empty_revalidation_checks_live_account(
    client, session, users, sync_enabled
):
    """Empty query retransforms still reject a deactivated account."""
    token = await _token(client)
    headers = {"authorization": f"Bearer {token}"}
    response = await client.post(
        "/sync/authorize", headers=headers, json={"resources": []}
    )
    assert response.status_code == 200
    await session.execute(
        sa.update(User).where(User.user_id == "dev-contributor").values(is_active=False)
    )
    response = await client.post(
        "/sync/authorize", headers=headers, json={"resources": []}
    )
    assert response.status_code == 401


async def test_bad_expired_and_wrong_audience_tokens_are_rejected(
    client, users, sync_enabled
):
    """Only valid, unexpired credentials scoped to Zero reach policy evaluation."""
    for changes in ({"exp": 1}, {"aud": "another-service"}, {"iss": "another-issuer"}):
        claims = {
            "sub": "dev-contributor",
            "aud": TOKEN_AUDIENCE,
            "iss": TOKEN_ISSUER,
            "iat": 1,
            "exp": 9999999999,
            "jti": "test",
            **changes,
        }
        token = jwt.encode(claims, KEY, algorithm="HS256")
        response = await client.post(
            "/sync/authorize",
            json={"resources": []},
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 401


async def test_permission_endpoint_writes_nothing_and_never_waits_on_a_writer(
    isolated_engine,
):
    """A transaction that changed an authorization source and stays open delays the
    answer by nothing, and the answer leaves no row behind."""
    async with isolated_engine.begin() as seed:
        await seed.execute(
            sa.insert(User).values(user_id="sync-writer", role="contributor")
        )
        await seed.execute(
            sa.insert(Task).values(
                org="sync-test",
                name="lock",
                version=1,
                digest="sha256:" + "e" * 64,
                contributor_id="sync-writer",
                title="Lock",
                domain="office",
                state=ReviewState.DRAFT,
                provenance=TaskProvenance.CONTRIBUTED,
                visibility=TaskVisibility.PRIVATE,
            )
        )
        task_id = await seed.scalar(sa.select(Task.task_id))
    principal = Principal(user_id="sync-writer", role=Role.CONTRIBUTOR)
    async with isolated_engine.begin() as writer:
        await writer.execute(
            sa.update(Task)
            .where(Task.task_id == task_id)
            .values(visibility=TaskVisibility.SHARED)
        )
        await writer.execute(
            sa.update(User).where(User.user_id == "sync-writer").values(role="admin")
        )
        async with isolated_engine.connect() as reader:
            from sqlalchemy.ext.asyncio import AsyncSession

            async with AsyncSession(bind=reader) as session:
                allowed = await asyncio.wait_for(
                    readable_resources(
                        session,
                        principal,
                        [SyncResource(kind="task", id=task_id)],
                    ),
                    timeout=1,
                )
                assert [(r.kind, str(r.id)) for r in allowed] == [
                    ("task", str(task_id))
                ]
                assert not session.in_transaction() or not session.dirty


async def test_a_second_kind_is_one_registry_row(session, users):
    """A kind registered with a loader is decided and returned with no other edit."""
    wanted = uuid4()

    async def load(_session, _principal, ids):
        """Allow every id asked."""
        return {"task": set(ids)}

    row = ReadKind("task", ("task",), load)
    principal = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    allowed = await readable_resources(
        session, principal, [SyncResource(kind="task", id=wanted)], (row,)
    )
    assert [(r.kind, r.id) for r in allowed] == [("task", wanted)]
    assert {row.asked for row in READ_KINDS} >= {
        "task",
        "trial",
        "job",
        "run_group",
        "analysis",
        "campaign",
    }


@pytest.mark.parametrize(
    "revocation", ["task_membership", "private_sample", "private_job", "purged_sample"]
)
async def test_review_event_grant_follows_task_and_frozen_evidence_revocation(
    client,
    session,
    users,
    sync_enabled,
    monkeypatch,
    bundle_storage,
    api_app,
    revocation,
):
    """A retained group grant cannot keep an opened private review authorized."""
    from test_human_reviews import EDITOR, OWNER, _cohort, _open

    from ge_api.db.tables import JobSubmission, RunGroupReviewEvent, Trial
    from ge_api.db.tables.human_reviews import HumanReviewSample

    benchmark_id, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path, opened = await _open(client, group_id, task_id, EDITOR)
    document = (
        path
        + f"/candidates/{opened['candidates'][0]['candidate_id']}/documents/revised"
    )
    assert (await client.get(document, headers=as_user(EDITOR))).status_code == 200
    event = await session.get(RunGroupReviewEvent, group_id)
    assert event is not None
    revision = event.revision
    samples = list(await session.scalars(sa.select(HumanReviewSample)))
    membership = {(sample.sample_id, sample.trial_id) for sample in samples}
    token = await _token(client, EDITOR)
    headers = {"authorization": f"Bearer {token}"}
    request = {"resources": [{"kind": "run_group", "id": str(group_id)}]}
    before = await client.post("/sync/authorize", headers=headers, json=request)
    assert before.status_code == 200, before.text
    assert {row["kind"] for row in before.json()["allowed"]} == {
        "run_group",
        "run_group_review",
    }
    if revocation == "task_membership":
        removed = await client.put(
            f"/custom-benchmarks/{benchmark_id}/tasks",
            json={"task_ids": [], "expected_task_ids": [str(task_id)]},
            headers=as_user(OWNER),
        )
        assert removed.status_code == 200, removed.text
    elif revocation == "private_sample":
        await session.execute(
            sa.update(Trial)
            .where(Trial.trial_id == samples[0].trial_id)
            .values(owner_only=True)
        )
        await session.commit()
    elif revocation == "private_job":
        job = await session.get(JobSubmission, samples[0].job_id)
        assert job is not None
        job.harbor_job_config = {**job.harbor_job_config, "owner_only": True}
        await session.commit()
    else:
        from datetime import UTC, datetime

        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == samples[0].job_id)
            .values(purged_at=datetime.now(UTC))
        )
        await session.commit()
    after = await client.post("/sync/authorize", headers=headers, json=request)
    assert after.status_code == 200, after.text
    assert after.json()["allowed"] == [{"kind": "run_group", "id": str(group_id)}]
    assert (
        await client.get(
            f"/run-groups/{group_id}/human-review", headers=as_user(EDITOR)
        )
    ).status_code == 404
    assert (await client.get(document, headers=as_user(EDITOR))).status_code == 404
    await session.refresh(event)
    assert event.revision > revision
    assert {
        (sample.sample_id, sample.trial_id)
        for sample in await session.scalars(sa.select(HumanReviewSample))
    } == membership


async def _unrelated_review_event(session, group_id):
    """Retain a separate reviewed task with no source association to the cohort."""
    from ge_api.db.tables import RunGroup, RunGroupReviewEvent, RunGroupTask

    source = await session.get(RunGroup, group_id)
    assert source is not None
    snapshot = await session.scalar(
        sa.select(RunGroupTask.review_snapshot).where(
            RunGroupTask.group_id == group_id,
            RunGroupTask.review_snapshot.is_not(None),
        )
    )
    assert snapshot is not None
    group = RunGroup(
        **{
            column.name: getattr(source, column.name)
            for column in RunGroup.__table__.columns
            if column.name not in {"group_id", "idempotency_key"}
        },
        group_id=uuid4(),
        idempotency_key=str(uuid4()),
    )
    task = Task(
        org="sync-test",
        name=str(uuid4()),
        version=1,
        digest="sha256:" + "f" * 64,
        contributor_id=source.submitted_by,
        title="Unrelated review",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add_all([group, task])
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.digest,
            ordinal=0,
            review_snapshot=snapshot,
        )
    )
    await session.commit()
    event = await session.get(RunGroupReviewEvent, group.group_id)
    assert event is not None
    return event, task


@pytest.mark.parametrize("source", ["task_share", "benchmark_member"])
async def test_review_events_follow_old_and_new_task_grant_associations(
    client, session, users, monkeypatch, bundle_storage, api_app, source
):
    """Grant inserts, moved associations and deletions notify only dependent groups."""
    from test_human_reviews import EDITOR, OWNER, _cohort

    from ge_api.db.tables import CustomBenchmarkTask, RunGroupReviewEvent, TaskShare

    benchmark_id, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    control, other_task = await _unrelated_review_event(session, group_id)
    event = await session.get(RunGroupReviewEvent, group_id)
    assert event is not None
    if source == "task_share":
        row = TaskShare(task_id=task_id, user_id=EDITOR, granted_by=OWNER)
    else:
        row = await session.scalar(
            sa.select(CustomBenchmarkTask).where(
                CustomBenchmarkTask.benchmark_id == benchmark_id,
                CustomBenchmarkTask.task_id == task_id,
            )
        )
        assert row is not None
        await session.delete(row)
        await session.commit()
        row = CustomBenchmarkTask(
            benchmark_id=benchmark_id,
            task_id=task_id,
            task_digest=(await session.get(Task, task_id)).digest,
            ordinal=0,
        )
    before, untouched = event.revision, control.revision
    session.add(row)
    await session.commit()
    await session.refresh(event)
    await session.refresh(control)
    assert event.revision > before
    assert control.revision == untouched
    before, untouched = event.revision, control.revision
    row.task_id = other_task.task_id
    if source == "benchmark_member":
        row.task_digest = other_task.digest
    await session.commit()
    await session.refresh(event)
    await session.refresh(control)
    assert event.revision > before
    assert control.revision > untouched
    before, untouched = control.revision, event.revision
    await session.delete(row)
    await session.commit()
    await session.refresh(event)
    await session.refresh(control)
    assert control.revision > before
    assert event.revision == untouched


@pytest.mark.parametrize("column", ["visibility", "state", "contributor_id"])
async def test_review_events_follow_task_access_fields_only(
    client, session, users, monkeypatch, bundle_storage, api_app, column
):
    """Task access mutations notify their reviews while unrelated edits stay quiet."""
    from test_human_reviews import EDITOR, _cohort

    from ge_api.db.tables import RunGroupReviewEvent

    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    control, _ = await _unrelated_review_event(session, group_id)
    event = await session.get(RunGroupReviewEvent, group_id)
    assert event is not None
    task = await session.get(Task, task_id)
    assert task is not None
    before, untouched = event.revision, control.revision
    task.title = "A title edit changes no review grant"
    await session.commit()
    await session.refresh(event)
    assert event.revision == before
    target = {
        "visibility": TaskVisibility.SHARED,
        "state": ReviewState.DRAFT,
        "contributor_id": EDITOR,
    }[column]
    assert getattr(task, column) != target
    setattr(task, column, target)
    await session.commit()
    await session.refresh(event)
    await session.refresh(control)
    assert event.revision > before
    assert control.revision == untouched


async def test_review_events_follow_retained_samples_after_trial_reassociation(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Frozen trial identity notifies its review after live job links disappear."""
    from test_human_reviews import _cohort, _open

    from ge_api.db.tables import RunGroupReviewEvent, Trial
    from ge_api.db.tables.human_reviews import HumanReviewSample

    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    await _open(client, group_id, task_id)
    control, _ = await _unrelated_review_event(session, group_id)
    event = await session.get(RunGroupReviewEvent, group_id)
    sample = await session.scalar(sa.select(HumanReviewSample))
    assert event is not None and sample is not None
    trial = await session.get(Trial, sample.trial_id)
    assert trial is not None
    membership = sample.sample_id, sample.trial_id, sample.job_id
    untouched = control.revision
    for changes in ({"job_id": None}, {"owner_only": True}, {"submitted_by": None}):
        before = event.revision
        for column, value in changes.items():
            setattr(trial, column, value)
        await session.commit()
        await session.refresh(event)
        assert event.revision > before
    before = event.revision
    await session.delete(trial)
    await session.commit()
    await session.refresh(event)
    await session.refresh(control)
    await session.refresh(sample)
    assert event.revision > before
    assert control.revision == untouched
    assert (sample.sample_id, sample.trial_id, sample.job_id) == membership


async def test_review_events_follow_inherited_frozen_evidence_grant(
    client, session, users, sync_enabled, monkeypatch, bundle_storage, api_app
):
    """Removing an upstream shared seed wakes a different group's frozen review."""
    from test_human_reviews import EDITOR, _cohort, _open

    from ge_api.db.tables import (
        Job,
        JobProviderPhase,
        JobSubmission,
        RunGroupReviewEvent,
        Trial,
    )
    from ge_api.db.tables.human_reviews import HumanReviewSample
    from ge_api.db.tables.run_groups import RunGroupJob

    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path, opened = await _open(client, group_id, task_id, EDITOR)
    source_event, source_task = await _unrelated_review_event(session, group_id)
    sample = await session.scalar(sa.select(HumanReviewSample))
    assert sample is not None
    original = await session.get(JobSubmission, sample.job_id)
    assert original is not None
    values = {
        column.name: getattr(original, column.name)
        for column in JobSubmission.__table__.columns
        if column.name != "job_id"
    }
    parent = JobSubmission(**{**values, "task_id": source_task.task_id}, job_id=uuid4())
    session.add(parent)
    await session.flush()
    child = JobSubmission(
        **{**values, "source_agent_job_id": parent.job_id}, job_id=uuid4()
    )
    session.add(child)
    await session.flush()
    session.add(Job(job_id=child.job_id, n_total_trials=1, harbor_payload={}))
    seed = RunGroupJob(
        group_id=source_event.group_id,
        task_id=source_task.task_id,
        job_id=parent.job_id,
    )
    session.add(seed)
    await session.flush()
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == sample.trial_id)
        .values(job_id=child.job_id)
    )
    await session.commit()
    event = await session.get(RunGroupReviewEvent, group_id)
    assert event is not None
    revision = event.revision
    from ge_core.ports.runner import RunStatus

    phase = JobProviderPhase(
        job_id=parent.job_id,
        phase="agent",
        provider="gcpbatch",
        external_job_name="sync-publication",
        output_digest="sha256:" + "a" * 64,
    )
    for column, value in (
        ("status", RunStatus.FAILED),
        ("output_dir", "publication-only"),
        (None, phase),
    ):
        await session.refresh(source_event)
        own_revision = source_event.revision
        if column is None:
            session.add(value)
        else:
            setattr(parent, column, value)
        await session.commit()
        await session.refresh(event)
        await session.refresh(source_event)
        assert event.revision == revision
        assert source_event.revision > own_revision
    headers = {"authorization": f"Bearer {await _token(client, EDITOR)}"}
    request = {"resources": [{"kind": "run_group", "id": str(group_id)}]}
    before = await client.post("/sync/authorize", headers=headers, json=request)
    assert {row["kind"] for row in before.json()["allowed"]} == {
        "run_group",
        "run_group_review",
    }
    await session.delete(seed)
    await session.commit()
    after = await client.post("/sync/authorize", headers=headers, json=request)
    assert after.json()["allowed"] == [{"kind": "run_group", "id": str(group_id)}]
    document = (
        path
        + f"/candidates/{opened['candidates'][0]['candidate_id']}/documents/revised"
    )
    assert (await client.get(document, headers=as_user(EDITOR))).status_code == 404
    await session.refresh(event)
    await session.refresh(sample)
    assert event.revision > revision
    assert sample.job_id == original.job_id


async def test_any_viewer_is_granted_a_campaign_and_an_unknown_id_is_not(
    client, session, users, fake_catalogs
):
    """A public campaign is everyone's, and the decision writes nothing."""
    started, _ = await _campaign(client, session, fake_catalogs)
    known = UUID(started["campaign_id"])
    viewer = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        """Keep each statement the decision runs."""
        statements.append(statement)

    engine = (await session.connection()).engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    allowed = await readable_resources(
        session,
        viewer,
        [
            SyncResource(kind="campaign", id=known),
            SyncResource(kind="campaign", id=uuid4()),
        ],
    )
    sa.event.remove(engine, "before_cursor_execute", record)

    assert [(r.kind, r.id) for r in allowed] == [("campaign", known)]
    assert statements
    assert all(s.lstrip().upper().startswith("SELECT") for s in statements)


@pytest.mark.parametrize("hidden", ["unpublished", "starting"])
async def test_a_campaign_that_is_not_public_is_refused(
    client, session, users, fake_catalogs, hidden
):
    """A benchmark gone private or a start that never finished reaches nobody."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    if hidden == "starting":
        change = sa.update(Campaign).where(Campaign.campaign_id == campaign_id)
        await session.execute(change.values(status="starting"))
    else:
        change = sa.update(Task).where(Task.task_id == jobs[0].task_id)
        await session.execute(change.values(visibility=TaskVisibility.PRIVATE))
    await session.commit()
    viewer = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)

    allowed = await readable_resources(
        session, viewer, [SyncResource(kind="campaign", id=campaign_id)]
    )

    assert allowed == []
