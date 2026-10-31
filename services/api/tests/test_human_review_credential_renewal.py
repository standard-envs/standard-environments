"""Current credentials renew frozen review displays without rerunning agents."""

import asyncio
import copy
import hashlib
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
import test_human_reviews as cohorts
from human_review_artifact_fixtures import (
    bundle,
    descriptor,
    resolved,
    review_session_factory,
    use_review_request_sessions,
)

from ge_api.db.tables import (
    JobCredential,
    JobLogRedactionContext,
    JobSubmission,
    Trial,
    User,
    UserCredential,
)
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.services import human_review_artifacts as artifacts
from ge_api.services import human_review_preparation as preparation
from ge_api.services import job_logs
from ge_api.services.human_review_access import renderer_policy_version
from ge_api.testing import as_user
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.ports.secrets import SecretNotFound

_NATIVE_PREPARE = artifacts.prepare_trial_review_artifacts
_CANONICAL_MATERIALS = job_logs.load_job_log_redaction_materials
_FUTURE_KEY = "fixtureNewOwnerKey-R7t6Y5u4I3o2P1"


@pytest.fixture
async def session(isolated_engine):
    """Use committed setup in the test's owned database for independent requests."""
    factory = review_session_factory(isolated_engine)
    async with factory() as writer:
        yield writer


@pytest.fixture(autouse=True)
def _request_sessions(api_app, session):
    """Match production commit and close boundaries with real request sessions."""
    api_app.state.review_request_sessions = use_review_request_sessions(
        api_app, session
    )


class _Vault:
    """Serve only synthetic material through the production secret-store protocol."""

    def __init__(self):
        """Retain synthetic refs and expose material-read failures to focused tests."""
        self.materials = {}
        self.reads = []
        self.failed = False

    async def put(self, secret):
        """Create an opaque reference without any external secret service."""
        reference = "fixture:" + str(uuid4())
        self.materials[reference] = secret
        return reference

    async def get(self, reference):
        """Return the exact current material or its canonical unavailable condition."""
        self.reads.append(reference)
        if self.failed:
            raise OSError("synthetic secret store unavailable")
        if reference not in self.materials:
            raise SecretNotFound(reference)
        return self.materials[reference]

    async def delete(self, reference):
        """Model material deletion independently of retained credential metadata."""
        self.materials.pop(reference, None)


def _auth(label):
    """Match the nested auth.json material unit registered by the credential service."""
    return json.dumps(
        {
            "tokens": {
                "access_token": "fixtureAccess-" + label + "-Q7w6E5r4T3y2",
                "refresh_token": "fixtureRefresh-" + label + "-U8i7O6p5A4s3",
            }
        }
    )


def _credential(reference, material, kind=CredentialKind.OAUTH_SUBSCRIPTION):
    """Use normal vault metadata rather than manufacturing a scrub certificate."""
    return UserCredential(
        user_id=cohorts.OWNER,
        provider=CredentialProvider.OPENAI,
        kind=kind,
        label="synthetic renewal",
        secret_ref=reference,
        fingerprint=hashlib.sha256(material.encode()).hexdigest()[:32],
        hint="synthetic",
    )


async def _current_cohort(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    tmp_path,
    *,
    printed_auth=False,
):
    """Keep current launch policy, real credential rows and complete retained files."""
    monkeypatch.setattr(cohorts, "DESCRIPTOR", descriptor().model_dump(mode="json"))
    _, group_id, task_id, rows = await cohorts._cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    monkeypatch.setattr(artifacts, "prepare_trial_review_artifacts", _NATIVE_PREPARE)
    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_materials", _CANONICAL_MATERIALS
    )
    vault = _Vault()
    material = _auth("A")
    reference = await vault.put(material)
    credential = _credential(reference, material)
    session.add(credential)
    await session.flush()
    job_ids = {current.job_id for _slot, current, _target in rows}
    for job in await session.scalars(
        sa.select(JobSubmission).where(JobSubmission.job_id.in_(job_ids))
    ):
        job.log_redaction_by_pattern = True
        session.add(
            JobCredential(
                job_id=job.job_id,
                role=CredentialRole.AGENT,
                credential_id=credential.credential_id,
            )
        )
    sources = {}
    for trial in await session.scalars(
        sa.select(Trial).where(Trial.job_id.in_(job_ids))
    ):
        directory = tmp_path / str(trial.trial_id)
        bundle(
            directory,
            revised="<p>Safe output "
            + (
                json.loads(material)["tokens"]["access_token"]
                if printed_auth
                else "without credentials"
            )
            + "</p>",
            extras={
                "edits.json": json.dumps(
                    {"refresh_token": json.loads(material)["tokens"]["refresh_token"]}
                ).encode()
            },
        )
        sources[trial.trial_id] = resolved(directory)
    await session.commit()
    api_app.state.services = replace(api_app.state.services, secrets=vault)

    async def resolve(_session, _principal, trial_id, **_options):
        """Substitute retained storage location after real source-job checks."""
        return sources[trial_id]

    monkeypatch.setattr(artifacts, "resolve_trial_artifacts", resolve)
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(JobLogRedactionContext)
        )
        == 0
    )
    return {
        "group_id": group_id,
        "task_id": task_id,
        "vault": vault,
        "credential_id": credential.credential_id,
        "original_ref": reference,
        "sources": sources,
        "slots": rows,
        "path": f"/run-groups/{group_id}/human-review/{task_id}",
    }


async def _rotate(session, state, label):
    """Change real current credential metadata and let its owner epoch trigger run."""
    material = _auth(label)
    reference = await state["vault"].put(material)
    credential = await session.get(UserCredential, state["credential_id"])
    credential.secret_ref = reference
    credential.fingerprint = hashlib.sha256(material.encode()).hexdigest()[:32]
    await session.commit()


async def _open(client, state):
    """Use the same explicit prepare then open flow as the browser client."""
    response = await client.post(
        state["path"] + "/prepare", headers=as_user(cohorts.OWNER)
    )
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "ready"
    opened = await client.post(state["path"] + "/open", headers=as_user(cohorts.OWNER))
    assert opened.status_code == 200, opened.text
    return opened.json()


async def _saved(client, state, opened):
    """Persist an exact categorical history row before changing credential material."""
    response = await client.put(
        state["path"] + "/decision",
        headers=as_user(cohorts.OWNER),
        json={
            "presentation_id": opened["presentation_id"],
            "expected_revision": 0,
            "idempotency_key": "renewal-none",
            "outcome": "none",
        },
    )
    assert response.status_code == 200, response.text


async def _frozen(session, collection_id):
    """Copy complete frozen rows before a renewal can change evidence or votes."""
    collection_id = UUID(collection_id)
    presentations = sa.select(HumanReviewPresentation.presentation_id).where(
        HumanReviewPresentation.collection_id == collection_id
    )
    result = []
    for model in (
        HumanReviewCollection,
        HumanReviewSample,
        HumanReviewPresentation,
        HumanReviewCandidate,
        HumanReviewDecision,
    ):
        table = model.__table__
        clause = (
            table.c.collection_id == collection_id
            if "collection_id" in table.c
            else table.c.presentation_id.in_(presentations)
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
    return copy.deepcopy(result)


async def _roots(session, collection_id):
    """Compare all frozen source coordinates and complete raw hashes across displays."""
    samples = await session.scalars(
        sa.select(HumanReviewSample).where(
            HumanReviewSample.collection_id == UUID(collection_id)
        )
    )
    return {
        (
            sample.trial_id,
            sample.job_id,
            sample.slot_id,
            sample.attempt_number,
            sample.evidence["baseline_sha256"],
            json.dumps(sample.evidence["boundary_evidence"], sort_keys=True),
            json.dumps(
                {
                    name: value["raw_sha256"]
                    for name, value in sample.evidence["files"].items()
                },
                sort_keys=True,
            ),
        )
        for sample in samples
    }


@pytest.mark.parametrize("change", ["oauth_rotation", "owner_key"])
async def test_available_current_material_renews_frozen_display_and_preserves_history(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, change
):
    """Current pattern-mode changes rebuild safely under the same static code policy."""
    state = await _current_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    first = await _open(client, state)
    await _saved(client, state, first)
    frozen = await _frozen(session, first["collection_id"])
    roots = await _roots(session, first["collection_id"])
    counts = [
        await session.scalar(sa.select(sa.func.count()).select_from(model))
        for model in (Trial, JobSubmission)
    ]
    static_policy = renderer_policy_version()
    if change == "oauth_rotation":
        await _rotate(session, state, "B")
    else:
        reference = await state["vault"].put(_FUTURE_KEY)
        session.add(_credential(reference, _FUTURE_KEY, CredentialKind.API_KEY))
        await session.commit()
    old_candidate = first["candidates"][0]["candidate_id"]
    old_path = state["path"] + f"/candidates/{old_candidate}/documents/revised"
    assert (
        await client.get(old_path, headers=as_user(cohorts.OWNER))
    ).status_code == 409
    assert (
        await client.get(state["path"], headers=as_user(cohorts.OWNER))
    ).status_code == 409
    current = await _open(client, state)
    assert renderer_policy_version() == static_policy
    assert current["renderer_policy_version"].startswith(static_policy + ":context:")
    assert current["collection_id"] != first["collection_id"]
    assert current["presentation_id"] != first["presentation_id"]
    assert current["previously_revealed"] and not current["revealed"]
    assert await _roots(session, current["collection_id"]) == roots
    assert await _frozen(session, first["collection_id"]) == frozen
    assert [
        await session.scalar(sa.select(sa.func.count()).select_from(model))
        for model in (Trial, JobSubmission)
    ] == counts
    assert (
        await client.get(old_path, headers=as_user(cohorts.OWNER))
    ).status_code == 409
    candidate = current["candidates"][0]["candidate_id"]
    displayed = await client.get(
        state["path"] + f"/candidates/{candidate}/documents/revised",
        headers=as_user(cohorts.OWNER),
    )
    assert displayed.status_code == 200
    assert "Safe output without credentials" in displayed.text
    detail = await client.get(state["path"], headers=as_user(cohorts.OWNER))
    assert detail.json()["collection_id"] == current["collection_id"]
    group = await client.get(
        f"/run-groups/{state['group_id']}/human-review", headers=as_user(cohorts.OWNER)
    )
    assert len(group.json()["tasks"]) == 1
    assert group.json()["tasks"][0]["eligible_count"] == 2
    assert not group.json()["tasks"][0]["reviewed"]
    history = await client.get(
        state["path"] + "/history", headers=as_user(cohorts.OWNER)
    )
    flags = {
        row["collection_id"]: row["is_current_policy"]
        for row in history.json()["presentations"]
    }
    assert flags == {first["collection_id"]: False, current["collection_id"]: True}


async def test_same_parent_retry_and_a_b_a_material_cycle_keep_distinct_frozen_versions(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """A restored fingerprint creates a fresh version linked to its parent."""
    state = await _current_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    first = await _open(client, state)
    await _rotate(session, state, "B")
    second = await _open(client, state)
    retried = await _open(client, state)
    assert retried["collection_id"] == second["collection_id"]
    await _rotate(session, state, "A")
    third = await _open(client, state)
    assert (
        len({first["collection_id"], second["collection_id"], third["collection_id"]})
        == 3
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(HumanReviewCollection)
        )
        == 3
    )
    assert await _roots(session, first["collection_id"]) == await _roots(
        session, third["collection_id"]
    )


@pytest.mark.parametrize("unavailable", ["revoked", "vault"])
async def test_unavailable_current_material_cannot_replace_or_mutate_frozen_history(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, unavailable
):
    """Revocation and failed vault reads never become renewable changes."""
    state = await _current_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    opened = await _open(client, state)
    await _saved(client, state, opened)
    frozen = await _frozen(session, opened["collection_id"])
    if unavailable == "revoked":
        credential = await session.get(UserCredential, state["credential_id"])
        credential.revoked_at = datetime.now(UTC)
        await session.commit()
    else:
        state["vault"].failed = True
    response = await client.post(
        state["path"] + "/prepare", headers=as_user(cohorts.OWNER)
    )
    assert response.status_code == 409
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(HumanReviewCollection)
        )
        == 1
    )
    assert await _frozen(session, opened["collection_id"]) == frozen


async def test_same_fingerprint_epoch_change_reuses_current_pattern_display(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """An owner epoch alone does not manufacture a new credential-context revision."""
    state = await _current_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    first = await _open(client, state)
    await session.execute(
        sa.update(User)
        .where(User.user_id == cohorts.OWNER)
        .values(display_scrub_generation=User.display_scrub_generation + 1)
    )
    await session.commit()
    current = await _open(client, state)
    assert current["collection_id"] == first["collection_id"]
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(HumanReviewCollection)
        )
        == 1
    )


async def test_group_listing_selects_latest_without_reading_any_vault_material(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Version selection for an expanded group stays a bounded metadata-only read."""
    state = await _current_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    await _open(client, state)
    await _rotate(session, state, "B")
    await _open(client, state)
    before = list(state["vault"].reads)
    state["vault"].failed = True
    response = await client.get(
        f"/run-groups/{state['group_id']}/human-review", headers=as_user(cohorts.OWNER)
    )
    assert response.status_code == 200
    assert len(response.json()["tasks"]) == 1
    assert response.json()["tasks"][0]["state"] == "ready"
    assert response.json()["tasks"][0]["eligible_count"] == 2
    assert state["vault"].reads == before


async def test_concurrent_context_renewal_shares_one_frozen_rebuild(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Concurrent preparation shares static-policy admission and one new revision."""
    state = await _current_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    await _open(client, state)
    await _rotate(session, state, "B")
    started, release, joined = threading.Event(), threading.Event(), asyncio.Event()
    native = artifacts.prepare_review_artifacts
    calls = 0

    class Flights(dict):
        """Expose the follower's existing-flight join without polling."""

        def get(self, key, default=None):
            """Signal only after the follower observes the current preparation owner."""
            value = super().get(key, default)
            if value is not None:
                joined.set()
            return value

    def blocked(*args, **kwargs):
        """Hold the first actual retained renderer after the reservation is acquired."""
        nonlocal calls
        calls += 1
        started.set()
        assert release.wait(timeout=5)
        return native(*args, **kwargs)

    monkeypatch.setattr(preparation, "_IN_FLIGHT", Flights())
    monkeypatch.setattr(artifacts, "prepare_review_artifacts", blocked)
    leader = asyncio.create_task(
        client.post(state["path"] + "/prepare", headers=as_user(cohorts.OWNER))
    )
    follower = None
    try:
        assert await asyncio.to_thread(started.wait, 5)
        follower = asyncio.create_task(
            client.post(state["path"] + "/prepare", headers=as_user(cohorts.OWNER))
        )
        await asyncio.wait_for(joined.wait(), timeout=5)
    finally:
        release.set()
    responses = await asyncio.gather(leader, follower)
    assert all(response.status_code == 200 for response in responses)
    assert len({response.json()["collection_id"] for response in responses}) == 1
    assert calls == 2
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(HumanReviewCollection)
        )
        == 2
    )


async def test_current_pattern_policy_rebuild_reuses_the_latest_frozen_source(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """A code-policy change uses the same immutable source path as context renewal."""
    state = await _current_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    first = await _open(client, state)
    await _saved(client, state, first)
    frozen = await _frozen(session, first["collection_id"])
    roots = await _roots(session, first["collection_id"])
    monkeypatch.setattr(artifacts, "POLICY_VERSION", artifacts.POLICY_VERSION + "-next")
    group = await client.get(
        f"/run-groups/{state['group_id']}/human-review", headers=as_user(cohorts.OWNER)
    )
    assert group.json()["tasks"][0]["state"] == "awaiting_preparation"
    current = await _open(client, state)
    assert current["collection_id"] != first["collection_id"]
    assert current["renderer_policy_version"].startswith(
        renderer_policy_version() + ":context:"
    )
    assert current["previously_revealed"]
    assert await _roots(session, current["collection_id"]) == roots
    assert await _frozen(session, first["collection_id"]) == frozen


async def test_rotation_cannot_republish_a_previously_masked_opaque_token_as_plaintext(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Available replacement material alone cannot certify old secret-bearing output."""
    state = await _current_cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        tmp_path,
        printed_auth=True,
    )
    first = await _open(client, state)
    await _saved(client, state, first)
    frozen = await _frozen(session, first["collection_id"])
    candidate = first["candidates"][0]["candidate_id"]
    path = state["path"] + f"/candidates/{candidate}/documents/revised"
    before = await client.get(path, headers=as_user(cohorts.OWNER))
    old_token = json.loads(_auth("A"))["tokens"]["access_token"]
    assert before.status_code == 200 and old_token not in before.text
    await _rotate(session, state, "B")
    assert (await client.get(path, headers=as_user(cohorts.OWNER))).status_code == 409
    response = await client.post(
        state["path"] + "/prepare", headers=as_user(cohorts.OWNER)
    )
    assert response.status_code == 409
    assert (
        "prior credential context cannot safely rebuild frozen content" in response.text
    )
    assert old_token not in response.text
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(HumanReviewCollection)
        )
        == 1
    )
    assert await _frozen(session, first["collection_id"]) == frozen


async def test_uncertified_legacy_shape_display_rebuilds_without_rewriting_saved_rows(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Uncertified legacy payloads can acquire safe canonical display bytes."""
    from ge_api.db.tables import RunGroup, RunGroupTask
    from ge_api.human_review_schemas import HumanReviewSave
    from ge_api.services.human_review_access import PRESENTATION_POLICY, _digest, _json
    from ge_core.scrubber import scrub, scrub_structure

    state = await _current_cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        tmp_path,
        printed_auth=True,
    )
    task = await session.scalar(
        sa.select(RunGroupTask).where(
            RunGroupTask.group_id == state["group_id"],
            RunGroupTask.task_id == state["task_id"],
        )
    )
    group = await session.get(RunGroup, state["group_id"])
    trials = list(
        await session.scalars(sa.select(Trial).where(Trial.task_id == state["task_id"]))
    )
    snapshot = task.review_snapshot
    members = []
    coverage = []
    with monkeypatch.context() as legacy_policy:
        legacy_policy.setattr(artifacts, "POLICY_VERSION", "html-revision-passive-v2")
        version = renderer_policy_version()
        for slot, current, target in state["slots"]:
            trial = next(item for item in trials if item.agent_name == target.harness)
            payload = artifacts.prepare_review_artifacts(
                state["sources"][trial.trial_id], descriptor()
            ).model_dump(mode="json")
            payload.pop("scrub_context", None)
            stored = await bundle_storage.put_bytes(
                _json(payload), content_type="application/json"
            )
            job = await session.get(JobSubmission, current.job_id)
            config = {
                "harness": target.harness,
                "harness_version": target.harness_version,
                "model_name": target.model_name,
                "model_provider": trial.model_provider,
                "resolved_model_name": trial.resolved_model_name,
                "evaluation_config": trial.evaluation_config,
                "evaluation_config_digest": trial.evaluation_config_digest,
                "launch_agent": scrub_structure(
                    job.harbor_job_config["agents"][slot.target_ordinal], scrub
                ),
            }
            members.append(
                dict(
                    sample_id=uuid4(),
                    slot_id=slot.slot_id,
                    trial_id=trial.trial_id,
                    job_id=current.job_id,
                    attempt_number=current.attempt_number,
                    configuration=config,
                    configuration_digest=_digest(config),
                    prepared_digest=stored.digest,
                    prepared_size=stored.size_bytes,
                    evidence={
                        key: value
                        for key, value in payload.items()
                        if key
                        not in {"documents", "changes", "provenance", "completion"}
                    },
                )
            )
            coverage.append({"slot_id": str(slot.slot_id), "state": "eligible"})
    collection = HumanReviewCollection(
        collection_id=uuid4(),
        group_id=state["group_id"],
        task_id=state["task_id"],
        task_digest=snapshot.get("executed_task_digest", task.task_digest),
        contract_digest=snapshot["digest"],
        contract_snapshot=snapshot,
        membership_digest=_digest([]),
        renderer_policy_version=version,
        state="waiting_for_artifacts",
        coverage=coverage,
        intended_count=group.target_count,
    )
    session.add(collection)
    await session.flush()
    samples = [
        HumanReviewSample(collection_id=collection.collection_id, **member)
        for member in members
    ]
    session.add_all(samples)
    await session.flush()
    collection.membership_digest = _digest(
        [
            {
                key: str(value) if isinstance(value, UUID) else value
                for key, value in member.items()
            }
            for member in members
        ]
    )
    collection.state = "ready"
    await session.flush()
    presentation = HumanReviewPresentation(
        presentation_id=uuid4(),
        collection_id=collection.collection_id,
        reviewer_id=cohorts.OWNER,
        policy_version=PRESENTATION_POLICY,
        revision=0,
    )
    session.add(presentation)
    await session.flush()
    session.add_all(
        [
            HumanReviewCandidate(
                candidate_id=uuid4(),
                presentation_id=presentation.presentation_id,
                collection_id=collection.collection_id,
                sample_id=sample.sample_id,
                ordinal=index,
                label=chr(ord("A") + index),
            )
            for index, sample in enumerate(samples)
        ]
    )
    await session.flush()
    decision = HumanReviewSave(
        presentation_id=presentation.presentation_id,
        expected_revision=0,
        idempotency_key="legacy-none",
        outcome="none",
        notes="Legacy vote retained",
    )
    session.add(
        HumanReviewDecision(
            presentation_id=presentation.presentation_id,
            revision=1,
            outcome="none",
            selected_candidate_ids=[],
            notes=decision.notes,
            idempotency_key=decision.idempotency_key,
            request_digest=_digest(decision.model_dump(mode="json")),
        )
    )
    presentation.revision = 1
    presentation.revealed_at = datetime.now(UTC)
    await session.commit()
    old_id = str(collection.collection_id)
    frozen = await _frozen(session, old_id)
    assert all("scrub_context" not in sample.evidence for sample in samples)
    current = await _open(client, state)
    assert current["collection_id"] != old_id
    assert current["previously_revealed"] and not current["revealed"]
    assert await _roots(session, current["collection_id"]) == await _roots(
        session, old_id
    )
    assert await _frozen(session, old_id) == frozen
    candidate = current["candidates"][0]["candidate_id"]
    displayed = await client.get(
        state["path"] + f"/candidates/{candidate}/documents/revised",
        headers=as_user(cohorts.OWNER),
    )
    old_token = json.loads(_auth("A"))["tokens"]["access_token"]
    assert displayed.status_code == 200 and old_token not in displayed.text
    history = await client.get(
        state["path"] + "/history", headers=as_user(cohorts.OWNER)
    )
    old = next(
        row for row in history.json()["presentations"] if row["collection_id"] == old_id
    )
    assert (
        old["decision"]["notes"] == "Legacy vote retained"
        and not old["is_current_policy"]
    )


async def test_pending_static_version_is_preserved_when_tagged_ready_version_publishes(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Ready publication never changes an immutable pending row's version identity."""
    from ge_api.db.tables import RunGroupTask
    from ge_api.services.human_review_access import _digest

    state = await _current_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    task = await session.scalar(
        sa.select(RunGroupTask).where(
            RunGroupTask.group_id == state["group_id"],
            RunGroupTask.task_id == state["task_id"],
        )
    )
    pending = HumanReviewCollection(
        collection_id=uuid4(),
        group_id=state["group_id"],
        task_id=state["task_id"],
        task_digest=task.review_snapshot.get("executed_task_digest", task.task_digest),
        contract_digest=task.review_snapshot["digest"],
        contract_snapshot=task.review_snapshot,
        membership_digest=_digest([]),
        renderer_policy_version=renderer_policy_version(),
        state="waiting_for_artifacts",
        intended_count=2,
        coverage=[],
    )
    session.add(pending)
    await session.commit()
    old_id = str(pending.collection_id)
    before = await _frozen(session, old_id)
    current = await _open(client, state)
    assert current["collection_id"] != old_id
    assert await _frozen(session, old_id) == before
    latest = await session.get(HumanReviewCollection, UUID(current["collection_id"]))
    assert latest.created_at > pending.created_at
    detail = await client.get(state["path"], headers=as_user(cohorts.OWNER))
    assert detail.json()["collection_id"] == current["collection_id"]


async def test_preloaded_shared_job_contexts_remain_bound_to_their_exact_trials():
    """Fresh sample IDs cannot reuse another model trial's identical job certificate."""
    from types import SimpleNamespace

    from ge_api.services.human_review_access import (
        HumanReviewConflict,
        _sample_scrub_contexts,
    )
    from ge_api.services.human_review_credentials import ReviewScrubContext
    from ge_core.ports.identity import Principal, Role
    from ge_core.scrubber import Scrubber

    job_id, first_trial, second_trial = uuid4(), uuid4(), uuid4()
    first = ReviewScrubContext(
        job_id,
        cohorts.OWNER,
        1,
        "same-fingerprint",
        Scrubber(),
        lineage=(first_trial, job_id),
    )
    second = replace(first, lineage=(second_trial, job_id))
    assert first.binding() == second.binding()
    samples = [
        SimpleNamespace(
            sample_id=uuid4(),
            trial_id=trial_id,
            job_id=job_id,
            evidence={"scrub_context": context.binding()},
        )
        for trial_id, context in ((first_trial, first), (second_trial, second))
    ]
    principal = Principal(user_id=cohorts.OWNER, role=Role.CONTRIBUTOR)
    preloaded = {uuid4(): first, uuid4(): second}
    resolved = await _sample_scrub_contexts(
        None, None, samples, principal=principal, prepared=preloaded
    )
    assert resolved[samples[0].sample_id] is first
    assert resolved[samples[1].sample_id] is second
    with pytest.raises(HumanReviewConflict, match="credential binding changed"):
        await _sample_scrub_contexts(
            None, None, samples, principal=principal, prepared={uuid4(): first}
        )
    with pytest.raises(HumanReviewConflict, match="credential binding changed"):
        await _sample_scrub_contexts(
            None,
            None,
            samples,
            principal=principal,
            prepared={samples[0].sample_id: second, samples[1].sample_id: first},
        )
    with pytest.raises(HumanReviewConflict, match="credential binding changed"):
        await _sample_scrub_contexts(
            None,
            None,
            samples[:1],
            principal=principal,
            prepared={uuid4(): replace(first, lineage=())},
        )
