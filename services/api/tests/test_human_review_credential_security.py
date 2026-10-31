"""Credential-bound review preparation and delivery over complete retained bundles."""

import asyncio
import base64
import json
import re
import struct
import threading
import zlib
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
import test_human_reviews as cohorts
from human_review_artifact_fixtures import (
    bundle,
    descriptor,
    png_fixture,
    resolved,
    review_session_factory,
    use_review_request_sessions,
)

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services import human_review_artifacts as artifacts
from ge_api.services import human_review_renderer as renderer
from ge_api.services import job_logs
from ge_api.services.job_log_redaction import JobLogRedactionUnavailable
from ge_api.testing import as_user

_OPAQUE = "fixtureOpaqueCredential-Z7a9q2D4m6R8"
_AUTH_LEAF = "fixtureAuthRefresh-Q8w7E6r5T4y3U2"
_MATERIALS = [_OPAQUE, json.dumps({"tokens": {"refresh_token": _AUTH_LEAF}})]


@pytest.fixture
async def session(isolated_engine):
    """Commit setup only inside the fixture-managed owned physical database."""
    async with review_session_factory(isolated_engine)() as writer:
        yield writer


@pytest.fixture(autouse=True)
def _request_sessions(api_app, session):
    """Use real per-request transactions and track their actual active sessions."""
    api_app.state.review_request_sessions = use_review_request_sessions(
        api_app, session
    )


async def _native_cohort(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    tmp_path,
    *,
    private_path=False,
):
    """Keep real collection/API preparation around complete native retained members."""
    prepare = artifacts.prepare_trial_review_artifacts
    monkeypatch.setattr(cohorts, "DESCRIPTOR", descriptor().model_dump(mode="json"))
    _, group_id, task_id, rows = await cohorts._cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    monkeypatch.setattr(artifacts, "prepare_trial_review_artifacts", prepare)
    job_ids = {current.job_id for _slot, current, _target in rows}
    for job in await session.scalars(
        sa.select(JobSubmission).where(JobSubmission.job_id.in_(job_ids))
    ):
        job.log_redaction_by_pattern = False
        job.harbor_job_config = {
            **job.harbor_job_config,
            "agents": [
                {
                    **agent,
                    "env": {**(agent.get("env") or {}), "FIXTURE_NOTE": _OPAQUE},
                }
                for agent in job.harbor_job_config["agents"]
            ],
        }
    trials = list(
        await session.scalars(sa.select(Trial).where(Trial.job_id.in_(job_ids)))
    )
    sources = {}
    encoded_leaf = "".join(f"&#{ord(character)};" for character in _AUTH_LEAF)
    css_secret = _OPAQUE[:12] + "/**/" + _OPAQUE[12:]
    for trial in trials:
        directory = tmp_path / str(trial.trial_id)
        output = bundle(
            directory,
            revised=(
                '<link rel="stylesheet" href="style.css"><img src="graphic.svg">'
                f'<title>{encoded_leaf}</title><p title="{encoded_leaf}">'
                f"plain {_OPAQUE}; entity {encoded_leaf}</p>"
            ),
            extras={
                "edits.json": json.dumps(
                    {"explanation": _AUTH_LEAF, "ordinary": _OPAQUE}
                ).encode(),
                "finished.json": json.dumps(
                    {"state": "sealed", "explanation": _AUTH_LEAF}
                ).encode(),
                "style.css": f'p{{font-family:"{css_secret}"}}'.encode(),
                "graphic.svg": f"<svg><text>{encoded_leaf}</text></svg>".encode(),
                **({_OPAQUE + ".txt": b"ordinary extra proof"} if private_path else {}),
            },
        )
        proof_path = output / "proof.json"
        proof = json.loads(proof_path.read_bytes())
        proof["explanation"] = _AUTH_LEAF
        proof_path.write_bytes(json.dumps(proof).encode())
        config = trial.harbor_payload["config"]
        agent = config["agent"]
        trial.harbor_payload = {
            **trial.harbor_payload,
            "config": {
                **config,
                "agent": {
                    **agent,
                    "env": {**(agent.get("env") or {}), "FIXTURE_NOTE": _OPAQUE},
                },
            },
        }
        sources[trial.trial_id] = resolved(directory)
    await session.commit()

    async def resolve(_session, _principal, trial_id, **_options):
        """Replace retained location while keeping real cohort ACL and source rows."""
        return sources[trial_id]

    state = {"materials": list(_MATERIALS), "unavailable": False, "calls": []}

    async def captured(_session, _store, job_id):
        """Supply complete synthetic captures without reading a secret store."""
        assert job_id in job_ids
        state["calls"].append(job_id)
        if state["unavailable"]:
            raise JobLogRedactionUnavailable("synthetic unavailable " + _AUTH_LEAF)
        return state["materials"]

    monkeypatch.setattr(artifacts, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(job_logs, "load_job_log_redaction_materials", captured)
    return group_id, task_id, state


async def test_job_materials_scrub_opaque_and_nested_auth_leaves_across_served_paths(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Plain prose and decoded HTML use the source job's exact captured scrubber."""
    group_id, task_id, state = await _native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    path, opened = await cohorts._open(client, group_id, task_id)
    candidate_id = opened["candidates"][0]["candidate_id"]
    calls_before_denial = len(state["calls"])
    document = await client.get(
        path + f"/candidates/{candidate_id}/documents/revised",
        headers=as_user(cohorts.VIEWER),
    )
    # Candidate IDs are reviewer-local; use the owner's identity for this presentation.
    assert document.status_code == 404
    assert len(state["calls"]) == calls_before_denial
    document = await client.get(
        path + f"/candidates/{candidate_id}/documents/revised",
        headers=as_user(cohorts.OWNER),
    )
    assert document.status_code == 200
    assert _OPAQUE not in document.text and _AUTH_LEAF not in document.text
    embedded = re.findall(
        r"data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)", document.json()["srcdoc"]
    )
    assert embedded
    assert all(_AUTH_LEAF.encode() not in base64.b64decode(value) for value in embedded)
    editor = await client.post(path + "/open", headers=as_user(cohorts.EDITOR))
    assert editor.status_code == 200
    editor_candidate = editor.json()["candidates"][0]["candidate_id"]
    editor_document = await client.get(
        path + f"/candidates/{editor_candidate}/documents/revised",
        headers=as_user(cohorts.EDITOR),
    )
    assert editor_document.status_code == 409
    assert editor_document.json()["detail"] == (
        "Images from another run owner are unavailable. "
        "The text redline remains available."
    )
    editor_redline = await client.get(
        path + f"/candidates/{editor_candidate}/documents/redline",
        headers=as_user(cohorts.EDITOR),
    )
    assert editor_redline.status_code == 200
    assert _OPAQUE not in editor_redline.text and _AUTH_LEAF not in editor_redline.text
    saved = await client.put(
        path + "/decision",
        json={
            "presentation_id": opened["presentation_id"],
            "expected_revision": 0,
            "idempotency_key": "fixture-none",
            "outcome": "none",
        },
        headers=as_user(cohorts.OWNER),
    )
    assert saved.status_code == 200
    evidence = await client.get(
        path + f"/candidates/{candidate_id}/evidence", headers=as_user(cohorts.OWNER)
    )
    exported = await client.get(path + "/export", headers=as_user(cohorts.OWNER))
    assert evidence.status_code == exported.status_code == 200
    for response in (saved, evidence, exported):
        assert _OPAQUE not in response.text and _AUTH_LEAF not in response.text
    assert state["calls"]


async def test_credential_member_names_are_refused_without_rewriting_evidence_identity(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Credential-bearing retained names cannot enter public proof keys."""
    group_id, task_id, _state = await _native_cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        tmp_path,
        private_path=True,
    )
    response = await client.post(
        f"/run-groups/{group_id}/human-review/{task_id}/prepare",
        headers=as_user(cohorts.OWNER),
    )
    assert response.status_code == 200
    assert response.json()["state"] == "insufficient_eligible_outputs"
    assert _OPAQUE not in response.text


def test_raster_guard_uses_the_same_exact_job_materials():
    """Raster bytes containing an opaque registered value are refused before base64."""
    scrubber, _fingerprint = job_logs.scrubber_for_materials(_MATERIALS)
    evidence = SimpleNamespace(
        raster_hashes=set(), raster_pixels=0, scrub=scrubber, notices=set()
    )
    image = png_fixture()
    body = b"comment\0" + _OPAQUE.encode()
    chunk = struct.pack(">I", len(body)) + b"tEXt" + body
    chunk += struct.pack(">I", zlib.crc32(b"tEXt" + body))
    payload = image[:-12] + chunk + image[-12:]
    with pytest.raises(artifacts.ReviewArtifactError) as error:
        renderer._data_image(payload, evidence, renderer._DisplayBudget(1024 * 1024))
    assert error.value.code == "scrubbed_asset"


@pytest.mark.parametrize("unavailable", [False, True])
@pytest.mark.parametrize("document", ["original", "revised", "redline", "evidence"])
async def test_cached_document_refuses_changed_or_unavailable_job_scrub_context(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    tmp_path,
    unavailable,
    document,
):
    """Cached displays require their original credential-context certificate."""
    group_id, task_id, state = await _native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    path, opened = await cohorts._open(client, group_id, task_id)
    if document == "evidence":
        saved = await client.put(
            path + "/decision",
            json={
                "presentation_id": opened["presentation_id"],
                "expected_revision": 0,
                "idempotency_key": "context-none",
                "outcome": "none",
            },
            headers=as_user(cohorts.OWNER),
        )
        assert saved.status_code == 200
    state["unavailable"] = unavailable
    if not unavailable:
        state["materials"] = [*_MATERIALS, "fixtureAdditionalCredential-V6b5N4m3A2s1D0"]
    candidate_id = opened["candidates"][0]["candidate_id"]
    suffix = "evidence" if document == "evidence" else "documents/" + document
    response = await client.get(
        path + f"/candidates/{candidate_id}/{suffix}", headers=as_user(cohorts.OWNER)
    )
    assert response.status_code == 409
    assert _OPAQUE not in response.text and _AUTH_LEAF not in response.text


async def test_missing_job_material_refuses_preparation_without_secret_error_text(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Unavailable canonical material cannot fall back to a shape-only preparation."""
    group_id, task_id, state = await _native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    state["unavailable"] = True
    response = await client.post(
        f"/run-groups/{group_id}/human-review/{task_id}/prepare",
        headers=as_user(cohorts.OWNER),
    )
    assert response.status_code == 409
    assert _AUTH_LEAF not in response.text


async def test_material_change_during_preparation_cannot_publish_old_context(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """An event-controlled credential race refuses the entire collection."""
    group_id, task_id, state = await _native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    started, release = threading.Event(), threading.Event()
    native = artifacts.prepare_review_artifacts

    def blocked(*args, **kwargs):
        """Hold the actual worker after its context capture and transaction closure."""
        assert api_app.state.review_request_sessions
        assert all(
            not request.in_transaction()
            for request in api_app.state.review_request_sessions
        )
        started.set()
        assert release.wait(timeout=5)
        return native(*args, **kwargs)

    monkeypatch.setattr(artifacts, "prepare_review_artifacts", blocked)
    pending = asyncio.create_task(
        client.post(
            f"/run-groups/{group_id}/human-review/{task_id}/prepare",
            headers=as_user(cohorts.OWNER),
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 5)
        state["materials"] = [*_MATERIALS, "fixtureRaceCredential-W8x7Y6z5A4b3C2"]
    finally:
        release.set()
    response = await asyncio.wait_for(pending, timeout=5)
    assert response.status_code == 409
    assert _AUTH_LEAF not in response.text


async def test_material_change_after_spooling_cannot_release_cached_bytes(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Delivery revalidates context after artifact I/O and before yielding any bytes."""
    from ge_api.services import human_review_reads as reads

    group_id, task_id, state = await _native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    path, opened = await cohorts._open(client, group_id, task_id)
    candidate_id = opened["candidates"][0]["candidate_id"]
    started, release = asyncio.Event(), asyncio.Event()
    native = reads._prepared_payload

    async def blocked(*args, **kwargs):
        """Expose the completed spool without holding an authorization transaction."""
        result = await native(*args, **kwargs)
        assert api_app.state.review_request_sessions
        assert all(
            not request.in_transaction()
            for request in api_app.state.review_request_sessions
        )
        started.set()
        await release.wait()
        return result

    monkeypatch.setattr(reads, "_prepared_payload", blocked)
    pending = asyncio.create_task(
        client.get(
            path + f"/candidates/{candidate_id}/documents/revised",
            headers=as_user(cohorts.OWNER),
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        state["unavailable"] = True
    finally:
        release.set()
    response = await asyncio.wait_for(pending, timeout=5)
    assert response.status_code == 409
    assert _AUTH_LEAF not in response.text


async def test_policy_rebuild_replaces_shape_only_display_without_rewriting_saved_roots(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """A policy bump recreates safe bytes from the same complete retained executions."""
    from ge_api.db.tables.human_reviews import HumanReviewSample

    group_id, task_id, _state = await _native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    native = artifacts.prepare_review_artifacts

    def shape_only(*args, **kwargs):
        """Model old shape-only rendering while retaining native source proof."""
        kwargs.pop("scrubber", None)
        return native(*args, **kwargs)

    monkeypatch.setattr(artifacts, "prepare_review_artifacts", shape_only)
    path, old = await cohorts._open(client, group_id, task_id)
    saved = await client.put(
        path + "/decision",
        json={
            "presentation_id": old["presentation_id"],
            "expected_revision": 0,
            "idempotency_key": "old-display-none",
            "outcome": "none",
        },
        headers=as_user(cohorts.OWNER),
    )
    assert saved.status_code == 200
    frozen = list(
        (
            await session.execute(
                sa.select(HumanReviewSample.__table__).order_by(
                    HumanReviewSample.sample_id
                )
            )
        ).mappings()
    )
    old_roots = {
        (
            row["trial_id"],
            json.dumps(row["evidence"]["boundary_evidence"], sort_keys=True),
            json.dumps(
                {
                    name: entry["raw_sha256"]
                    for name, entry in row["evidence"]["files"].items()
                },
                sort_keys=True,
            ),
        )
        for row in frozen
    }
    trial_count = await session.scalar(sa.select(sa.func.count()).select_from(Trial))
    monkeypatch.setattr(artifacts, "prepare_review_artifacts", native)
    monkeypatch.setattr(artifacts, "POLICY_VERSION", artifacts.POLICY_VERSION + "-next")
    old_doc = await client.get(
        path + f"/candidates/{old['candidates'][0]['candidate_id']}/documents/revised",
        headers=as_user(cohorts.OWNER),
    )
    assert old_doc.status_code == 409
    _, current = await cohorts._open(client, group_id, task_id)
    assert current["collection_id"] != old["collection_id"]
    candidate_id = current["candidates"][0]["candidate_id"]
    safe = await client.get(
        path + f"/candidates/{candidate_id}/documents/revised",
        headers=as_user(cohorts.OWNER),
    )
    assert safe.status_code == 200
    assert _OPAQUE not in safe.text and _AUTH_LEAF not in safe.text
    all_rows = list(
        (await session.execute(sa.select(HumanReviewSample.__table__))).mappings()
    )
    assert all(row in all_rows for row in frozen)
    new_rows = [
        row for row in all_rows if str(row["collection_id"]) == current["collection_id"]
    ]
    assert {
        (
            row["trial_id"],
            json.dumps(row["evidence"]["boundary_evidence"], sort_keys=True),
            json.dumps(
                {
                    name: entry["raw_sha256"]
                    for name, entry in row["evidence"]["files"].items()
                },
                sort_keys=True,
            ),
        )
        for row in new_rows
    } == old_roots
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(Trial))
        == trial_count
    )


async def test_unchanged_captured_material_survives_unrelated_owner_epoch_change(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Unchanged captured material keeps the same frozen samples after epoch changes."""
    from ge_api.db.tables import User

    group_id, task_id, _state = await _native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    path, opened = await cohorts._open(client, group_id, task_id)
    await session.execute(
        sa.update(User)
        .where(User.user_id == cohorts.OWNER)
        .values(display_scrub_generation=User.display_scrub_generation + 1)
    )
    await session.commit()
    candidate_id = opened["candidates"][0]["candidate_id"]
    response = await client.get(
        path + f"/candidates/{candidate_id}/documents/revised",
        headers=as_user(cohorts.OWNER),
    )
    assert response.status_code == 200
    assert _OPAQUE not in response.text and _AUTH_LEAF not in response.text
    current = await client.get(path, headers=as_user(cohorts.OWNER))
    assert current.json()["collection_id"] == opened["collection_id"]


async def test_capture_metadata_invalidation_during_material_load_is_withheld(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
):
    """Capture-row invalidation cannot hide behind unchanged returned material."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from ge_api.db.tables import JobLogRedactionContext

    group_id, task_id, state = await _native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    job_id = await session.scalar(
        sa.select(Trial.job_id).where(Trial.task_id == task_id)
    )
    context_id = uuid4()
    session.add(
        JobLogRedactionContext(
            context_id=context_id,
            job_id=job_id,
            secret_ref="synthetic-capture-reference",
        )
    )
    await session.commit()
    path, opened = await cohorts._open(client, group_id, task_id)
    candidate_id = opened["candidates"][0]["candidate_id"]
    entered, release = asyncio.Event(), asyncio.Event()
    captured = job_logs.load_job_log_redaction_materials

    async def blocked(*args, **kwargs):
        """Hold returned canonical material before its metadata certification."""
        material = await captured(*args, **kwargs)
        entered.set()
        await release.wait()
        return material

    monkeypatch.setattr(job_logs, "load_job_log_redaction_materials", blocked)
    pending = asyncio.create_task(
        client.get(
            path + f"/candidates/{candidate_id}/documents/revised",
            headers=as_user(cohorts.OWNER),
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await session.execute(
            sa.update(JobLogRedactionContext)
            .where(JobLogRedactionContext.context_id == context_id)
            .values(invalidated_at=datetime.now(UTC))
        )
        await session.commit()
    finally:
        release.set()
    response = await asyncio.wait_for(pending, timeout=5)
    assert response.status_code == 409
    assert _AUTH_LEAF not in response.text
    assert state["calls"]


async def _prepare_with_available_dependencies(
    session, principal, trial_id, store, storage
):
    """Supply only dependencies present in the inspected frozen/current signature."""
    import inspect

    options = {"storage": storage}
    if (
        "secrets"
        in inspect.signature(artifacts.prepare_trial_review_artifacts).parameters
    ):
        options["secrets"] = store
    return await artifacts.prepare_trial_review_artifacts(
        session, principal, trial_id, descriptor(), **options
    )


@pytest.mark.parametrize(
    "caller,purpose", [(cohorts.OWNER, "replace"), ("dev-admin", "additional")]
)
async def test_regrade_preparation_scrubs_original_agent_and_current_grader_material(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    tmp_path,
    caller,
    purpose,
):
    """Real regrade admission and copied output require both job contexts."""
    import hashlib
    import shutil
    from dataclasses import replace
    from datetime import UTC, datetime
    from uuid import UUID

    from test_additional_gradings import JUDGE_A, _finish
    from test_human_review_credential_renewal import _credential, _Vault
    from test_jobs_api import _failed_grading_source

    from ge_api.db.tables import (
        JobCredential,
        JobEnv,
        RunGroupAttemptCurrentExecution,
        TrialReward,
        UserCredential,
    )
    from ge_api.services.bundles import ingest_bundle
    from ge_api.services.human_review_artifacts import ReviewArtifactError
    from ge_api.testing import local_trial_dir, ship_local_run, write_bundle
    from ge_core.models.credential import CredentialKind, CredentialRole
    from ge_core.models.trial import RewardStatus
    from ge_core.ports.identity import Principal, Role

    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=cohorts.OWNER, role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "source-task"),
        )
    ).task
    await session.commit()
    source_secret = "fixtureOriginalAgentToken-C8v7B6n5M4k3L2"
    grader_secret = "fixtureCurrentJudgeToken-A9s8D7f6G5h4J3"
    source_bytes = {}

    def write_review(trial_dir):
        """Add complete authored review bytes before the native source fixture ships."""
        output = bundle(
            trial_dir,
            revised=f"<p>Safe control {source_secret}</p>",
            extras={"edits.json": json.dumps({"explanation": source_secret}).encode()},
        )
        resolved(trial_dir)
        source_bytes["after"] = (output / "after.htm").read_bytes()

    source, original, source_dir = await _failed_grading_source(
        client,
        api_app,
        session,
        task,
        tmp_path,
        suffix="review-credential-lineage",
        prepare=write_review,
    )
    source.env = [JobEnv(name="REWARDKIT_JUDGE", value="codex")]
    original.exception_type = None
    original.harbor_payload = {
        **original.harbor_payload,
        "_ge_evidence_authority": "batch_attested",
    }
    session.add(
        TrialReward(
            trial_id=original.trial_id,
            dimension="reward",
            value=0.4,
            status=RewardStatus.SCORED,
        )
    )
    vault = _Vault()
    source_ref = await vault.put(source_secret)
    source_credential = _credential(source_ref, source_secret, CredentialKind.API_KEY)
    session.add(source_credential)
    await session.flush()
    session.add(
        JobCredential(
            job_id=source.job_id,
            role=CredentialRole.AGENT,
            credential_id=source_credential.credential_id,
        )
    )
    source.log_redaction_by_pattern = True
    await session.commit()
    api_app.state.services = replace(api_app.state.services, secrets=vault)
    created = await client.post(
        "/settings/credentials",
        headers=as_user(caller),
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "lineage judge",
            "secret": grader_secret,
        },
    )
    assert created.status_code == 201, created.text
    added = await client.post(
        f"/trials/{original.trial_id}/retry-grading",
        headers=as_user(caller),
        json={
            "env": JUDGE_A,
            "judge_credential_id": created.json()["credential_id"],
            "purpose": purpose,
        },
    )
    assert added.status_code == 202, added.text
    graded = await _finish(session, task, added.json()["job_id"], reward=0.7)
    current = await session.get(
        JobSubmission, UUID(added.json()["job_id"]), populate_existing=True
    )
    assert current.submitted_by == caller
    assert current.source_agent_job_id == source.job_id
    assert current.grading_purpose == purpose
    assert current.credential_for(CredentialRole.AGENT) is None
    assert current.credential_for(CredentialRole.JUDGE) == UUID(
        created.json()["credential_id"]
    )
    assert all(
        entry["action"] == "regrade"
        for entry in current.harbor_job_config["source_jobs"]
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupAttemptCurrentExecution)
            .where(RunGroupAttemptCurrentExecution.job_id == current.job_id)
        )
        == 0
    )
    current_dir = local_trial_dir(
        tmp_path / "graded-output", current, graded.trial_name
    )
    current_dir.mkdir(parents=True)
    for name in ("agent", "artifacts"):
        shutil.copytree(source_dir / name, current_dir / name, dirs_exist_ok=True)
    (current_dir / "result.json").write_text(json.dumps(graded.harbor_payload))
    output = current_dir / "artifacts/retention-root/editor/final"
    completion_path = output / "finished.json"
    completion = json.loads(completion_path.read_bytes())
    completion["judge_note"] = grader_secret
    completion_path.write_text(json.dumps(completion))
    proof_path = output / "proof.json"
    proof = json.loads(proof_path.read_bytes())
    proof["judge_note"] = grader_secret
    proof["output_sha256"]["finished.json"] = hashlib.sha256(
        completion_path.read_bytes()
    ).hexdigest()
    proof_path.write_text(json.dumps(proof))
    current.log_redaction_by_pattern = True
    await ship_local_run(session, current, bundle_storage)
    await session.commit()
    principal = Principal(
        user_id=caller, role=Role.ADMIN if caller == "dev-admin" else Role.CONTRIBUTOR
    )
    async with review_session_factory(session.bind)() as request_session:
        prepared = await _prepare_with_available_dependencies(
            request_session, principal, graded.trial_id, vault, bundle_storage
        )
    assert prepared is not None
    payload = json.dumps(prepared.model_dump(mode="json"))
    assert source_secret not in payload and grader_secret not in payload
    assert "Safe control" in prepared.documents["revised"]
    assert prepared.scrub_context is not None
    assert {item["job_id"] for item in prepared.scrub_context["contributors"]} == {
        str(source.job_id),
        str(current.job_id),
    }
    assert str(original.trial_id) in prepared.scrub_context["lineage"]
    assert (
        prepared.files["after.htm"].raw_sha256
        == hashlib.sha256(source_bytes["after"]).hexdigest()
    )
    assert (
        prepared.files["after.htm"].raw_sha256
        == hashlib.sha256((output / "after.htm").read_bytes()).hexdigest()
    )
    current.source_agent_job_id = current.job_id
    await session.commit()
    async with review_session_factory(session.bind)() as request_session:
        with pytest.raises(ReviewArtifactError) as lineage_error:
            await _prepare_with_available_dependencies(
                request_session, principal, graded.trial_id, vault, bundle_storage
            )
    assert lineage_error.value.code == "unavailable_credentials"
    current.source_agent_job_id = source.job_id
    await session.commit()
    source_row = await session.get(UserCredential, source_credential.credential_id)
    source_row.revoked_at = datetime.now(UTC)
    await session.commit()
    async with review_session_factory(session.bind)() as request_session:
        with pytest.raises(ReviewArtifactError) as error:
            await _prepare_with_available_dependencies(
                request_session, principal, graded.trial_id, vault, bundle_storage
            )
    assert error.value.code == "unavailable_credentials"
