"""Synthetic retained cohorts exercise categorical persistence and authorization."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError
from test_benchmark_sharing_custom_run_access import _custom

from ge_api.db.tables import (
    Job,
    JobSubmission,
    RunGroup,
    RunGroupTarget,
    Task,
    Trial,
    TrialReward,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
)
from ge_api.deps import get_object_storage
from ge_api.human_review_schemas import HumanReviewSave
from ge_api.services.human_review_artifacts import (
    PreparedReviewArtifacts,
    ReviewArtifactError,
)
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
EDITOR = "dev-reviewer"
VIEWER = "dev-lab"
DESCRIPTOR = dict(
    version=1,
    method="n_way_preference",
    group_by="task_version",
    candidates="selected_trials",
    min_candidates=2,
    reveal="after_selection",
    artifact_root="/logs/artifacts/revision",
    original="before.html",
    revised="after.html",
    changes="changes.json",
    provenance="evidence.json",
    completion="done.json",
    completion_field="state",
    completion_values=["finished"],
)


def _prepared(marker: str = "synthetic") -> PreparedReviewArtifacts:
    """Match the renderer's complete CAS payload without asserting model quality."""
    from ge_api.services.human_review_artifacts import (
        POLICY_VERSION,
        scrub_policy_version,
    )
    from ge_api.services.job_logs import scrubber_for_materials

    return PreparedReviewArtifacts(
        policy_version=POLICY_VERSION,
        scrub_version=scrub_policy_version(),
        scrub_context={"owner_id": OWNER, "fingerprint": scrubber_for_materials([])[1]},
        boundary="steps/1",
        boundary_evidence={"result_sha256": "d" * 64, "manifest_sha256": "e" * 64},
        baseline_sha256="a" * 64,
        documents={
            name: f"<p>Synthetic {name}</p>"
            for name in ("original", "revised", "redline")
        },
        document_sha256={name: "b" * 64 for name in ("original", "revised", "redline")},
        changes={"explanation": "private explanation"},
        provenance={"private": marker},
        completion={"state": "finished"},
        files={},
        notices=(),
    )


async def _cohort(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    *,
    finish=True,
    role="task_score",
    task_count=1,
):
    """Launch only the inert test runner and retain production-shaped slot receipts."""
    del users
    benchmark, tasks, body = await _custom(session, EDITOR, count=task_count)
    task = tasks[0]
    task.review_metadata = {
        "metadata": {"human_review": DESCRIPTOR, "ge": {"machine_result_role": role}}
    }
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=VIEWER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    body["run"] = {
        "agents": ["nop", "oracle"],
        "n_attempts": 1,
        "sandbox": {"provider": "docker"},
    }
    await session.commit()
    response = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    rows = (
        await session.execute(
            sa.select(
                RunGroupAttemptSlot, RunGroupAttemptCurrentExecution, RunGroupTarget
            )
            .join(
                RunGroupAttemptCurrentExecution,
                RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
            )
            .join(
                RunGroupTarget,
                sa.and_(
                    RunGroupTarget.group_id == RunGroupAttemptSlot.group_id,
                    RunGroupTarget.ordinal == RunGroupAttemptSlot.target_ordinal,
                ),
            )
            .where(RunGroupAttemptSlot.group_id == group_id)
        )
    ).all()
    for job_id in {current.job_id for _slot, current, _target in rows}:
        job = await session.get(JobSubmission, job_id)
        job.log_redaction_by_pattern = False

    async def captured(_session, _store, _job_id):
        """Use a complete empty capture through the canonical scrubber contract."""
        return []

    monkeypatch.setattr(
        "ge_api.services.job_logs.load_job_log_redaction_materials", captured
    )
    if finish:
        retained_jobs = set()
        for slot, current, target in rows:
            executed_task = await session.get(Task, slot.task_id)
            job = await session.get(JobSubmission, current.job_id)
            job.status = RunStatus.SUCCEEDED
            if job.job_id not in retained_jobs:
                session.add(
                    Job(
                        job_id=job.job_id,
                        n_total_trials=len(job.harbor_job_config["agents"]),
                        harbor_payload={},
                    )
                )
                retained_jobs.add(job.job_id)
            session.add(
                Trial(
                    trial_id=uuid4(),
                    job_id=job.job_id,
                    task_id=executed_task.task_id,
                    task_digest=executed_task.digest,
                    task_name=executed_task.name,
                    trial_name=f"synthetic-{slot.target_ordinal}",
                    agent_name=target.harness,
                    submitted_by=OWNER,
                    credential_source="unknown",
                    harbor_payload={
                        "_ge_evidence_authority": "host_attested",
                        "agent_result": {},
                        "config": {
                            "agent": job.harbor_job_config["agents"][
                                slot.target_ordinal
                            ]
                        },
                    },
                    finished_at=datetime.now(UTC),
                )
            )
        await session.commit()

    async def prepare(_session, _principal, trial_id, _descriptor, **_options):
        """Stand in for retained artifact preparation, never a model execution."""
        return _prepared(str(trial_id))

    def storage():
        """Read the same isolated CAS store preparation writes."""
        return bundle_storage

    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", prepare
    )
    api_app.dependency_overrides[get_object_storage] = storage
    return benchmark.benchmark_id, group_id, task.task_id, rows


async def _open(client, group_id, task_id, user=OWNER):
    """Prepare and open the caller's reusable private presentation."""
    path = f"/run-groups/{group_id}/human-review/{task_id}"
    prepared = await client.post(path + "/prepare", headers=as_user(user))
    assert prepared.status_code == 200, prepared.text
    opened = await client.post(path + "/open", headers=as_user(user))
    assert opened.status_code == 200, opened.text
    return path, opened.json()


@pytest.mark.parametrize(
    "outcome,count", [("favorite", 1), ("tie", 2), ("none", 0), ("skip", 0)]
)
async def test_personal_decisions_are_durable_categorical_and_reveal_every_outcome(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    outcome,
    count,
):
    """All portable outcomes persist exact selections and expose retained identities."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path, opened = await _open(client, group_id, task_id)
    assert not opened["revealed"] and opened["decision"] is None
    assert all(candidate["identity"] is None for candidate in opened["candidates"])
    assert (
        "trial_id" not in str(opened)
        and "nop" not in str(opened)
        and "oracle" not in str(opened)
    )
    before = await client.get(path + "/export", headers=as_user(OWNER))
    assert before.status_code == 409
    ids = [candidate["candidate_id"] for candidate in opened["candidates"]]
    doc = await client.get(
        path + f"/candidates/{ids[0]}/documents/revised", headers=as_user(OWNER)
    )
    assert doc.status_code == 200 and "Synthetic revised" in doc.json()["srcdoc"]
    explanation = await client.get(
        path + f"/candidates/{ids[0]}/evidence", headers=as_user(OWNER)
    )
    assert explanation.status_code == 409
    body = dict(
        presentation_id=opened["presentation_id"],
        expected_revision=0,
        idempotency_key="first",
        outcome=outcome,
        selected_candidate_ids=ids[:count],
        notes="Human explanation",
    )
    saved = await client.put(path + "/decision", json=body, headers=as_user(OWNER))
    assert saved.status_code == 200, saved.text
    assert saved.headers["etag"] == '"1"'
    assert saved.headers["cache-control"] == "private, no-store"
    assert saved.json()["revealed"] and saved.json()["decision"]["outcome"] == outcome
    reloaded = await client.get(path, headers=as_user(OWNER))
    assert reloaded.json() == saved.json()
    reopened = await client.post(path + "/open", headers=as_user(OWNER))
    assert [
        candidate["candidate_id"] for candidate in reopened.json()["candidates"]
    ] == ids
    exported = await client.get(path + "/export", headers=as_user(OWNER))
    assert exported.status_code == 200
    assert exported.json()["revisions"][0]["selected_candidate_ids"] == ids[:count]
    assert exported.json()["task_digest"].startswith("sha256:")
    assert all(
        row["projection"]["source"] == "machine" and row["projection"]["value"] is None
        for row in exported.json()["machine_measures"]
    )
    assert (
        exported.json()["contract_snapshot"]["executed_task_digest"]
        == exported.json()["task_digest"]
    )
    explanation = await client.get(
        path + f"/candidates/{ids[0]}/evidence", headers=as_user(OWNER)
    )
    assert explanation.json()["changes"]["explanation"] == "private explanation"
    replay = await client.put(path + "/decision", json=body, headers=as_user(OWNER))
    assert replay.status_code == 200 and replay.json()["revision"] == 1
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(HumanReviewDecision)
        )
        == 1
    )
    summary = await client.get(
        f"/run-groups/{group_id}/human-review", headers=as_user(OWNER)
    )
    assert summary.json()["tasks"][0]["reviewed"] is True


async def test_stale_foreign_and_changed_body_edits_do_not_overwrite_revisions(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
):
    """Revision and membership checks reject stale or forged candidate decisions."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path, opened = await _open(client, group_id, task_id)
    ids = [candidate["candidate_id"] for candidate in opened["candidates"]]
    body = dict(
        presentation_id=opened["presentation_id"],
        expected_revision=0,
        idempotency_key="one",
        outcome="favorite",
        selected_candidate_ids=ids[:1],
    )
    assert (
        await client.put(path + "/decision", json=body, headers=as_user(OWNER))
    ).status_code == 200
    for change in (dict(notes="changed"), dict(idempotency_key="two")):
        response = await client.put(
            path + "/decision", json={**body, **change}, headers=as_user(OWNER)
        )
        assert response.status_code == 409
    foreign = await client.put(
        path + "/decision",
        json={
            **body,
            "expected_revision": 1,
            "idempotency_key": "foreign",
            "selected_candidate_ids": [str(uuid4())],
        },
        headers=as_user(OWNER),
    )
    assert foreign.status_code == 409
    changed = await client.put(
        path + "/decision",
        json={
            **body,
            "expected_revision": 1,
            "idempotency_key": "two",
            "outcome": "skip",
            "selected_candidate_ids": [],
        },
        headers=as_user(OWNER),
    )
    assert changed.status_code == 200 and changed.json()["revealed"]
    export = await client.get(path + "/export", headers=as_user(OWNER))
    assert [row["outcome"] for row in export.json()["revisions"]] == [
        "favorite",
        "skip",
    ]
    decision = await session.scalar(
        sa.select(HumanReviewDecision).where(HumanReviewDecision.revision == 1)
    )
    with pytest.raises(DBAPIError) as rejected:
        async with session.begin_nested():
            await session.execute(
                sa.update(HumanReviewDecision)
                .where(HumanReviewDecision.presentation_id == decision.presentation_id)
                .values(notes="overwrite")
            )
    assert rejected.value.orig.sqlstate == "23514"


async def test_editor_isolation_view_read_only_and_revoked_handles(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
):
    """Personal mappings never cross users, and revocation closes every saved handle."""
    benchmark_id, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path, owner = await _open(client, group_id, task_id)
    owner_id = owner["candidates"][0]["candidate_id"]
    editor = await client.post(path + "/open", headers=as_user(EDITOR))
    assert editor.status_code == 200
    assert {c["candidate_id"] for c in editor.json()["candidates"]}.isdisjoint(
        {c["candidate_id"] for c in owner["candidates"]}
    )
    foreign = await client.get(
        path + f"/candidates/{owner_id}/documents/revised", headers=as_user(EDITOR)
    )
    assert foreign.status_code == 404
    assert (await client.get(path, headers=as_user(VIEWER))).status_code == 200
    assert (
        await client.post(path + "/open", headers=as_user(VIEWER))
    ).status_code == 403
    vote = dict(
        presentation_id=editor.json()["presentation_id"],
        expected_revision=0,
        idempotency_key="view",
        outcome="skip",
    )
    assert (
        await client.put(path + "/decision", json=vote, headers=as_user(VIEWER))
    ).status_code == 403
    await session.execute(
        sa.delete(CustomBenchmarkShare).where(
            CustomBenchmarkShare.benchmark_id == benchmark_id,
            CustomBenchmarkShare.user_id == EDITOR,
        )
    )
    await session.commit()
    candidate_id = editor.json()["candidates"][0]["candidate_id"]
    for suffix in (
        "",
        "/export",
        "/reveal",
        f"/candidates/{candidate_id}/documents/revised",
    ):
        assert (
            await client.get(path + suffix, headers=as_user(EDITOR))
        ).status_code == 404
    assert (
        await client.put(path + "/decision", json=vote, headers=as_user(EDITOR))
    ).status_code == 404
    assert (await client.get(path, headers=as_user("dev-dev"))).status_code == 404


async def test_publication_wait_is_durable_and_ready_membership_freezes(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
):
    """Terminal receipts wait for artifacts and ready membership freezes."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path = f"/run-groups/{group_id}/human-review/{task_id}"

    async def waiting(*_args, **_kwargs):
        """Represent a native terminal event arriving before retained publication."""
        raise ReviewArtifactError("missing_artifacts", "not published")

    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", waiting
    )
    response = await client.post(path + "/prepare", headers=as_user(OWNER))
    assert (
        response.status_code == 200
        and response.json()["state"] == "waiting_for_artifacts"
    )
    assert (await client.get(path, headers=as_user(OWNER))).json()[
        "state"
    ] == "waiting_for_artifacts"

    async def available(*_args, **_kwargs):
        """Represent publication without rerunning the already completed agent."""
        return _prepared()

    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts",
        available,
    )
    _, opened = await _open(client, group_id, task_id)
    collection = await session.scalar(
        sa.select(HumanReviewCollection)
        .join(
            HumanReviewPresentation,
            HumanReviewPresentation.collection_id
            == HumanReviewCollection.collection_id,
        )
        .where(
            HumanReviewPresentation.presentation_id == UUID(opened["presentation_id"])
        )
    )
    assert collection.state == "ready"
    sample = await session.scalar(
        sa.select(HumanReviewSample).where(
            HumanReviewSample.collection_id == collection.collection_id
        )
    )
    with pytest.raises(DBAPIError) as rejected:
        async with session.begin_nested():
            await session.execute(
                sa.update(HumanReviewSample)
                .where(HumanReviewSample.sample_id == sample.sample_id)
                .values(prepared_digest="sha256:" + "f" * 64)
            )
    assert rejected.value.orig.sqlstate == "23514"
    again = await client.post(path + "/prepare", headers=as_user(OWNER))
    assert again.json()["presentation_id"] == opened["presentation_id"]
    assert await session.scalar(sa.select(sa.func.count()).select_from(RunGroup)) == 1


@pytest.mark.parametrize(
    "outcome,ids",
    [("favorite", []), ("tie", [uuid4()]), ("none", [uuid4()]), ("skip", [uuid4()])],
)
def test_invalid_outcome_shapes_are_rejected(outcome, ids):
    """The request contract cannot reinterpret malformed categories as preference."""
    with pytest.raises(ValidationError):
        HumanReviewSave(
            presentation_id=uuid4(),
            expected_revision=0,
            idempotency_key="shape",
            outcome=outcome,
            selected_candidate_ids=ids,
        )


@pytest.mark.parametrize("save_first", [False, True])
async def test_share_revocation_serializes_with_saving_personal_decision(
    client,
    isolated_engine,
    monkeypatch,
    bundle_storage,
    api_app,
    save_first,
):
    """A save commits before revocation or observes it and records no revision."""
    import asyncio
    from contextlib import suppress

    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_benchmark_sharing_authoring_locks import _wait_locked

    from ge_api.db.tables import User
    from ge_api.deps import get_session
    from ge_api.services.benchmark_sharing import require_share_manager
    from ge_api.services.human_reviews import HumanReviewNotFound, save_human_review
    from ge_core.ports.identity import Principal, Role

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        seed.add_all(
            User(user_id=name, role=role)
            for name, role in (
                (OWNER, Role.CONTRIBUTOR),
                (EDITOR, Role.CONTRIBUTOR),
                (VIEWER, Role.LAB),
                ("dev-admin", Role.ADMIN),
            )
        )
        await seed.commit()

        async def session_override():
            """Use independent committed transactions for the concurrency proof."""
            async with factory() as request_session:
                yield request_session
                await request_session.commit()

        api_app.dependency_overrides[get_session] = session_override
        benchmark_id, group_id, task_id, _ = await _cohort(
            client, seed, None, monkeypatch, bundle_storage, api_app
        )
        await seed.commit()
        path, opened = await _open(client, group_id, task_id, user=EDITOR)
        assert (await client.get(path, headers=as_user(EDITOR))).status_code == 200
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    editor = Principal(user_id=EDITOR, role=Role.CONTRIBUTOR)
    body = HumanReviewSave(
        presentation_id=opened["presentation_id"],
        expected_revision=0,
        idempotency_key="race",
        outcome="skip",
    )
    pending = None

    async def revoke(db):
        """Use the central sharing authority lock before deleting the live grant."""
        await require_share_manager(db, owner, benchmark_id)
        await db.execute(
            sa.delete(CustomBenchmarkShare).where(
                CustomBenchmarkShare.benchmark_id == benchmark_id,
                CustomBenchmarkShare.user_id == EDITOR,
            )
        )

    async with factory() as writer, factory() as changer, factory() as observer:
        try:
            if save_first:
                await save_human_review(
                    writer,
                    editor,
                    group_id,
                    task_id,
                    body,
                    secret_store=api_app.state.services.secrets,
                )
                pid = await changer.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(revoke(changer))
                await _wait_locked(observer, pid, pending)
                await writer.commit()
                await asyncio.wait_for(pending, 5)
                await changer.commit()
            else:
                await revoke(changer)
                pid = await writer.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    save_human_review(
                        writer,
                        editor,
                        group_id,
                        task_id,
                        body,
                        secret_store=api_app.state.services.secrets,
                    )
                )
                await _wait_locked(observer, pid, pending)
                await changer.commit()
                with pytest.raises(HumanReviewNotFound):
                    await asyncio.wait_for(pending, 5)
                await writer.rollback()
            count = await observer.scalar(
                sa.select(sa.func.count()).select_from(HumanReviewDecision)
            )
            assert count == int(save_first)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await writer.rollback()
            await changer.rollback()


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_native_target_mapping_handles_aliases_and_refuses_ambiguity(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    ambiguous,
):
    """Frozen native agent coordinates survive promoted provider model rewrites."""
    from copy import deepcopy

    _, group_id, task_id, rows = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    trials = list(await session.scalars(sa.select(Trial).order_by(Trial.agent_name)))
    job = await session.get(JobSubmission, rows[0][1].job_id)
    config = deepcopy(job.harbor_job_config)
    for slot, _current, target in rows:
        ordinal = slot.target_ordinal
        trial = next(trial for trial in trials if trial.agent_name == target.harness)
        target.harness = "codex"
        target.model_name = f"display/model-{ordinal}"
        native = {
            "name": "codex",
            "model_name": f"provider/model-{ordinal}",
            "kwargs": {"reasoning_effort": "high"},
        }
        config["agents"][ordinal] = native
        trial.agent_name = "codex"
        trial.model_name = f"ingest/rewritten-{ordinal}"
        trial.harbor_payload = {
            **trial.harbor_payload,
            "config": {
                "agent": {**native, "model_name": "unknown/ambiguous"}
                if ambiguous
                else native
            },
        }
    job.harbor_job_config = config
    await session.commit()
    path = f"/run-groups/{group_id}/human-review/{task_id}"
    response = await client.post(path + "/prepare", headers=as_user(OWNER))
    assert response.status_code == 200, response.text
    if ambiguous:
        assert response.json()["state"] == "insufficient_eligible_outputs"
        assert response.json()["eligible_count"] == 0
        assert response.json()["coverage"] == [
            {"state": "unavailable", "reason": "invalid_execution_mapping", "count": 2}
        ]
    else:
        assert response.json()["state"] == "ready"
        assert response.json()["eligible_count"] == 2


async def test_integrity_machine_values_export_separately_from_categorical_choices(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
):
    """A saved none does not replace raw integrity values or become a quality zero."""
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    for trial_id in await session.scalars(sa.select(Trial.trial_id)):
        session.add(
            TrialReward(
                trial_id=trial_id, dimension="reward", value=1.0, status="scored"
            )
        )
    await session.commit()
    path, opened = await _open(client, group_id, task_id)
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="none",
            outcome="none",
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    exported = (await client.get(path + "/export", headers=as_user(OWNER))).json()
    assert exported["presentation"]["decision"]["outcome"] == "none"
    assert all(
        row["projection"]["value"] == 1.0
        and row["projection"]["quality_value"] is None
        and row["projection"]["role"] == "execution_integrity"
        and row["dimensions"][0]["value"] == 1.0
        for row in exported["machine_measures"]
    )


@pytest.mark.parametrize("changed_policy", ["renderer", "scrub"])
async def test_display_policy_versions_preserve_saved_history_and_execution_roots(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    changed_policy,
):
    """New display versions retain old votes and reuse the same executions."""
    from copy import deepcopy

    from ge_api.services import human_review_artifacts as artifacts

    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path, original = await _open(client, group_id, task_id)
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=original["presentation_id"],
            expected_revision=0,
            idempotency_key="original-vote",
            outcome="favorite",
            selected_candidate_ids=[original["candidates"][0]["candidate_id"]],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    original_id = UUID(original["collection_id"])
    original_presentation = UUID(original["presentation_id"])

    async def frozen_rows():
        """Read stored values independently of ORM identity-map state."""
        result = []
        for model in (
            HumanReviewCandidate,
            HumanReviewCollection,
            HumanReviewSample,
            HumanReviewPresentation,
            HumanReviewDecision,
        ):
            table = model.__table__
            clause = (
                table.c.collection_id == original_id
                if "collection_id" in table.c
                else table.c.presentation_id == original_presentation
            )
            result.append(
                [
                    dict(row)
                    for row in (
                        await session.execute(
                            sa.select(table)
                            .where(clause)
                            .order_by(*table.primary_key.columns)
                        )
                    ).mappings()
                ]
            )
        return deepcopy(result)

    before = await frozen_rows()
    original_samples = list(
        await session.scalars(
            sa.select(HumanReviewSample).where(
                HumanReviewSample.collection_id == original_id
            )
        )
    )
    roots = {
        (
            sample.slot_id,
            sample.trial_id,
            sample.job_id,
            sample.attempt_number,
            sample.configuration_digest,
        )
        for sample in original_samples
    }
    counts = [
        await session.scalar(sa.select(sa.func.count()).select_from(model))
        for model in (RunGroup, JobSubmission, Job, Trial)
    ]
    old_renderer = artifacts.POLICY_VERSION
    old_scrub = artifacts.scrub_policy_version()
    if changed_policy == "renderer":
        monkeypatch.setattr(artifacts, "POLICY_VERSION", old_renderer + "-next")
    else:

        def changed_scrubber():
            """Change only the scrubber policy, preserving execution data."""
            return "sha256:" + "f" * 64

        monkeypatch.setattr(artifacts, "scrub_policy_version", changed_scrubber)
    old_document = await client.get(
        path
        + f"/candidates/{original['candidates'][0]['candidate_id']}/documents/revised",
        headers=as_user(OWNER),
    )
    assert old_document.status_code == 409
    pending = await client.get(path, headers=as_user(OWNER))
    assert pending.json()["state"] == "awaiting_preparation"
    assert pending.json()["previously_revealed"] is True
    _, current = await _open(client, group_id, task_id)
    assert current["collection_id"] != str(original_id)
    assert current["presentation_id"] != str(original_presentation)
    assert current["renderer_policy_version"] != original["renderer_policy_version"]
    assert current["previously_revealed"] and not current["revealed"]
    new_samples = list(
        await session.scalars(
            sa.select(HumanReviewSample).where(
                HumanReviewSample.collection_id == UUID(current["collection_id"])
            )
        )
    )
    assert {
        (
            sample.slot_id,
            sample.trial_id,
            sample.job_id,
            sample.attempt_number,
            sample.configuration_digest,
        )
        for sample in new_samples
    } == roots
    assert await frozen_rows() == before
    assert [
        await session.scalar(sa.select(sa.func.count()).select_from(model))
        for model in (RunGroup, JobSubmission, Job, Trial)
    ] == counts
    stale = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=original["presentation_id"],
            expected_revision=0,
            idempotency_key="stale-none",
            outcome="none",
        ),
        headers=as_user(OWNER),
    )
    assert stale.status_code == 409
    current_saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=current["presentation_id"],
            expected_revision=0,
            idempotency_key="current-skip",
            outcome="skip",
        ),
        headers=as_user(OWNER),
    )
    assert current_saved.status_code == 200 and current_saved.json()["revealed"]
    history = await client.get(path + "/history", headers=as_user(OWNER))
    assert (
        history.status_code == 200
        and history.headers["cache-control"] == "private, no-store"
    )
    assert {row["decision"]["outcome"] for row in history.json()["presentations"]} == {
        "favorite",
        "skip",
    }
    old_export = await client.get(
        path + f"/export?collection_id={original_id}", headers=as_user(OWNER)
    )
    assert old_export.status_code == 200, old_export.text
    assert old_export.json()["revisions"][0]["outcome"] == "favorite"
    assert old_export.json()["display_policy"] == {
        "renderer": old_renderer,
        "scrub": old_scrub,
    }
    assert old_export.json()["presentation"]["is_current_policy"] is False
    assert await frozen_rows() == before
    assert (
        await client.get(
            path + f"/export?collection_id={uuid4()}", headers=as_user(OWNER)
        )
    ).status_code == 404
    foreign = await client.get(path + "/history", headers=as_user(EDITOR))
    assert foreign.status_code == 200 and foreign.json()["presentations"] == []
