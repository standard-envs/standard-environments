"""Synthetic retained cohorts exercise categorical persistence and authorization."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from human_review_artifact_fixtures import prepare_as_worker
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
        ReviewFileEvidence,
    )

    return PreparedReviewArtifacts(
        policy_version=POLICY_VERSION,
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
        files={
            "after.htm": ReviewFileEvidence(
                raw_sha256="c" * 64,
                scrubbed_sha256="f" * 64,
                display_sha256="b" * 64,
                raw_bytes=24,
            )
        },
        notices=(),
    )


async def _benchmark(session, *, role="task_score", task_count=1):
    """Create a review-declared benchmark and the launch body its groups reuse."""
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
    await session.commit()
    return benchmark, task, body


async def _launch(client, session, body, agents, *, finish=True):
    """Launch one group of *agents* and, if *finish*, retain production-shaped runs."""
    body = dict(
        body,
        idempotency_key=f"{body['idempotency_key']}:{uuid4().hex}",
        run={
            "agents": list(agents),
            "n_attempts": 1,
            "sandbox": {"provider": "docker"},
        },
    )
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
    if finish:
        await _finish(session, rows)
    await session.commit()
    return group_id, rows


async def _finish(session, rows):
    """Mark each slot's job succeeded and retain one trial per target."""
    retained_jobs = set()
    for slot, current, target in rows:
        executed_task = await session.get(Task, slot.task_id)
        job = await session.get(JobSubmission, current.job_id)
        job.status = RunStatus.SUCCEEDED
        job.finished_at = datetime.now(UTC)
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
                        "agent": job.harbor_job_config["agents"][slot.target_ordinal]
                    },
                },
                finished_at=datetime.now(UTC),
            )
        )
    await session.commit()


def _stub_preparation(monkeypatch, bundle_storage, api_app):
    """Stand in for retained artifacts and scrubbing, never a model execution."""

    async def captured(_session, _store, _job_id):
        """Use a complete empty capture through the canonical scrubber contract."""
        return []

    async def prepare(_session, _principal, trial_id, _descriptor, **_options):
        """Return a complete synthetic display for each trial."""
        return _prepared(str(trial_id))

    def storage():
        """Read the same isolated CAS store preparation writes."""
        return bundle_storage

    monkeypatch.setattr(
        "ge_api.services.job_logs.load_job_log_redaction_materials", captured
    )
    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", prepare
    )
    api_app.dependency_overrides[get_object_storage] = storage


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
    benchmark, task, body = await _benchmark(session, role=role, task_count=task_count)
    group_id, rows = await _launch(
        client, session, body, ["nop", "oracle"], finish=finish
    )
    _stub_preparation(monkeypatch, bundle_storage, api_app)
    return benchmark.benchmark_id, group_id, task.task_id, rows


async def test_a_revealed_identity_carries_no_hash_of_unscrubbed_bytes(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A digest of raw bytes would confirm a guess at a secret the scrubber removed."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path, opened = await _open(client, group_id, task_id)
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="reveal",
            outcome="skip",
            selected_candidate_ids=[],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    _, revealed = await _open(client, group_id, task_id)
    exported = await client.get(path + "/export", headers=as_user(OWNER))
    for reply in (str(revealed), str(exported.json())):
        assert "scrubbed_sha256" in reply
        assert "raw_sha256" not in reply and "raw_bytes" not in reply
        assert "result_sha256" not in reply and "manifest_sha256" not in reply


@pytest.mark.parametrize("operator", ["dev-admin", "dev-dev"])
async def test_operators_review_the_benchmarks_they_may_launch(
    client, session, users, monkeypatch, bundle_storage, api_app, operator
):
    """Reviews follow `benchmark_access`, so a launcher is never refused its own run."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    read = await client.get(
        f"/run-groups/{group_id}/human-review", headers=as_user(operator)
    )
    assert read.status_code == 200, read.text
    assert read.json()["can_review"] is True
    _, opened = await _open(client, group_id, task_id, user=operator)
    assert opened["presentation_id"] is not None


async def test_a_purged_run_closes_the_review_for_operators_too(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """`trial_visible_to` skips the purge for operators, so reviews check it too."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path, opened = await _open(client, group_id, task_id, user="dev-admin")
    candidate = opened["candidates"][0]["candidate_id"]
    sample = await session.scalar(sa.select(HumanReviewSample).limit(1))
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == sample.job_id)
        .values(purged_at=datetime.now(UTC))
    )
    await session.commit()
    document = path + f"/candidates/{candidate}/documents/revised"
    for response in (
        await client.post(path + "/open", headers=as_user("dev-admin")),
        await client.get(document, headers=as_user("dev-admin")),
    ):
        assert response.status_code == 404, response.text


async def test_an_export_keeps_why_a_machine_measure_failed(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """A failed dimension exports the message and attempts the rewards route returns."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    for trial_id in await session.scalars(sa.select(Trial.trial_id)):
        session.add(
            TrialReward(
                trial_id=trial_id,
                dimension="reward",
                value=None,
                status="errored",
                error="grader timed out",
                kind="agent_failed",
            )
        )
    await session.commit()
    path, opened = await _open(client, group_id, task_id)
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="skip",
            outcome="skip",
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    exported = (await client.get(path + "/export", headers=as_user(OWNER))).json()
    assert all(
        row["dimensions"][0]["error"] == "grader timed out"
        and row["dimensions"][0]["attempts"] is None
        for row in exported["machine_measures"]
    )


async def test_opening_never_prepares_in_the_api(
    client, session, users, monkeypatch, bundle_storage, api_app
):
    """Preparation reads whole files, so only the worker runs it; opening waits."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    path = f"/run-groups/{group_id}/human-review/{task_id}"

    async def refuse(*_args, **_kwargs):
        """Fail if a request reaches retained outputs."""
        raise AssertionError("the API process must not read retained outputs")

    monkeypatch.setattr(
        "ge_api.services.human_review_artifacts.prepare_trial_review_artifacts", refuse
    )
    prepare = await client.post(path + "/prepare", headers=as_user(OWNER))
    assert prepare.status_code == 404
    assert (
        await client.post(path + "/open", headers=as_user(OWNER))
    ).status_code == 409
    read = await client.get(path, headers=as_user(OWNER))
    assert read.json()["state"] == "awaiting_preparation"


async def _open(client, group_id, task_id, user=OWNER):
    """Prepare as the worker does, then open the caller's reusable presentation."""
    path = f"/run-groups/{group_id}/human-review/{task_id}"
    await prepare_as_worker(client, group_id, task_id, user)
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
    assert doc.status_code == 200 and "Synthetic revised" in doc.text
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
    assert all(row["reward"] is None for row in exported.json()["machine_measures"])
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
    prepared = await prepare_as_worker(client, group_id, task_id, OWNER)
    assert prepared["state"] == "waiting_for_artifacts"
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
    again = await prepare_as_worker(client, group_id, task_id, OWNER)
    assert again["presentation_id"] == opened["presentation_id"]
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
    prepared = await prepare_as_worker(client, group_id, task_id, OWNER)
    if ambiguous:
        assert prepared["state"] == "insufficient_eligible_outputs"
        assert prepared["eligible_count"] == 0
        assert prepared["coverage"] == [
            {"state": "unavailable", "reason": "invalid_execution_mapping", "count": 2}
        ]
    else:
        assert prepared["state"] == "ready"
        assert prepared["eligible_count"] == 2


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
        row["reward"] == 1.0 and row["dimensions"][0]["value"] == 1.0
        for row in exported["machine_measures"]
    )
