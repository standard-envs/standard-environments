"""Public review projections keep canonical credential certificates server-private."""

import copy
from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
import test_human_review_credential_renewal as renewal
import test_human_review_credential_security as native
from human_review_artifact_fixtures import use_review_request_sessions
from test_human_review_credential_security import (
    session as credential_session,
)
from test_human_reviews import OWNER, _open, _prepared

from ge_api.db.tables import UserCredential
from ge_api.db.tables.human_reviews import HumanReviewSample
from ge_api.human_review_schemas import HumanReviewCandidateRead, HumanReviewRead
from ge_api.services import human_review_artifacts as artifacts
from ge_api.services import human_review_reads as reads
from ge_api.services.job_logs import scrubber_for_materials
from ge_api.testing import as_user

session = credential_session


def test_public_identity_schema_drops_private_binding():
    """Direct public model serialization excludes a retained private certificate."""
    private_evidence = _prepared().model_dump(mode="json")
    private_evidence["raster_documents"] = ["original", "revised"]
    for name in ("documents", "changes", "provenance", "completion"):
        private_evidence.pop(name)
    original = copy.deepcopy(private_evidence)
    candidate = HumanReviewCandidateRead(
        candidate_id=uuid4(),
        label="A",
        identity={
            "trial_id": str(uuid4()),
            "job_id": str(uuid4()),
            "slot_id": str(uuid4()),
            "attempt_number": 1,
            "configuration": {"agent": "nop"},
            "configuration_digest": "sha256:" + "a" * 64,
            "evidence": private_evidence,
        },
    )
    public = candidate.model_dump(mode="json")
    assert private_evidence == original
    assert "scrub_context" not in public["identity"]["evidence"]
    assert "raster_documents" not in candidate.model_dump_json()
    assert original["scrub_context"]["fingerprint"] not in candidate.model_dump_json()
    assert public["identity"]["evidence"] == {
        key: value
        for key, value in original.items()
        if key not in {"scrub_context", "raster_documents"}
    }


async def test_private_binding_never_leaves_revealed_routes(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    tmp_path,
):
    """Saved response and exports hide certificates while private CAS stays exact."""
    api_app.state.review_request_sessions = use_review_request_sessions(
        api_app, session
    )
    group_id, task_id, state = await native._native_cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        tmp_path,
    )
    path, opened = await _open(client, group_id, task_id)
    samples = list(
        await session.scalars(
            sa.select(HumanReviewSample).order_by(HumanReviewSample.sample_id)
        )
    )
    evidence_before = [copy.deepcopy(sample.evidence) for sample in samples]
    receipts_before = [
        (sample.prepared_digest, sample.prepared_size) for sample in samples
    ]
    await session.close()
    cas_before = [
        await reads._prepared_payload(bundle_storage, sample) for sample in samples
    ]
    expected = scrubber_for_materials(state["materials"])[1]
    assert all(
        evidence["scrub_context"]["fingerprint"] == expected
        for evidence in evidence_before
    )
    assert all(
        payload["scrub_context"] == evidence["scrub_context"]
        for payload, evidence in zip(cas_before, evidence_before, strict=True)
    )
    saved = await client.put(
        path + "/decision",
        headers=as_user(OWNER),
        json={
            "presentation_id": opened["presentation_id"],
            "expected_revision": 0,
            "idempotency_key": "private-certificate-before",
            "outcome": "skip",
            "selected_candidate_ids": [],
        },
    )
    responses = {"saved": saved}
    for suffix in ("", "/export", "/history", "/reveal"):
        responses[suffix or "get"] = await client.get(
            path + suffix, headers=as_user(OWNER)
        )
    candidate = opened["candidates"][0]["candidate_id"]
    responses["evidence"] = await client.get(
        path + f"/candidates/{candidate}/evidence",
        headers=as_user(OWNER),
    )
    assert all(response.status_code == 200 for response in responses.values())
    after = list(
        await session.scalars(
            sa.select(HumanReviewSample)
            .order_by(HumanReviewSample.sample_id)
            .execution_options(populate_existing=True)
        )
    )
    assert [sample.evidence for sample in after] == evidence_before
    assert [
        (sample.prepared_digest, sample.prepared_size) for sample in after
    ] == receipts_before
    await session.close()
    assert [
        await reads._prepared_payload(bundle_storage, sample) for sample in after
    ] == cas_before
    assert responses["evidence"].json()["changes"]
    assert responses["/history"].json()["presentations"]
    leaked = [
        name
        for name, response in responses.items()
        if expected in response.text or '"scrub_context"' in response.text
    ]
    assert not leaked, f"private credential binding exposed by: {leaked}"


def test_nested_lineage_identity_drops_private_and_unknown_evidence_fields():
    """Nested reviews omit private lineage and unknown file metadata."""
    private = _prepared().model_dump(mode="json")
    fingerprint = private["scrub_context"]["fingerprint"]
    private["scrub_context"] = {
        "lineage": [str(uuid4()), str(uuid4())],
        "contributors": [{"job_id": str(uuid4()), "fingerprint": fingerprint}],
    }
    private["future_private_metadata"] = fingerprint
    file_evidence = {
        "raw_sha256": "a" * 64,
        "scrubbed_sha256": "b" * 64,
        "display_sha256": "c" * 64,
        "raw_bytes": 42,
    }
    private["files"] = {
        "after.htm": {**file_evidence, "future_private_metadata": fingerprint}
    }
    original = copy.deepcopy(private)
    review = HumanReviewRead.model_validate(
        {
            "group_id": uuid4(),
            "task_id": uuid4(),
            "state": "ready",
            "intended_count": 1,
            "eligible_count": 1,
            "unavailable_count": 0,
            "candidates": [
                {
                    "candidate_id": uuid4(),
                    "label": "A",
                    "identity": {"evidence": private},
                }
            ],
        }
    )
    public = review.model_dump(mode="json")["candidates"][0]["identity"]["evidence"]
    assert set(public) == {
        "policy_version",
        "scrub_version",
        "boundary",
        "boundary_evidence",
        "baseline_sha256",
        "document_sha256",
        "files",
        "notices",
    }
    assert public["files"] == {"after.htm": file_evidence}
    assert fingerprint not in review.model_dump_json()
    assert private == original


async def test_historical_binding_stays_private_in_reads_exports_and_replay(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    tmp_path,
):
    """History hides certificates and links saved decisions to old exports."""
    api_app.state.review_request_sessions = use_review_request_sessions(
        api_app, session
    )
    group_id, task_id, state = await native._native_cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        tmp_path,
    )
    path, opened = await _open(client, group_id, task_id)
    body = {
        "presentation_id": opened["presentation_id"],
        "expected_revision": 0,
        "idempotency_key": "private-history",
        "outcome": "skip",
        "selected_candidate_ids": [],
    }
    saved = await client.put(path + "/decision", headers=as_user(OWNER), json=body)
    replay = await client.put(path + "/decision", headers=as_user(OWNER), json=body)
    assert saved.status_code == replay.status_code == 200
    assert saved.json() == replay.json()
    frozen = await renewal._frozen(session, opened["collection_id"])
    await session.close()
    monkeypatch.setattr(artifacts, "POLICY_VERSION", artifacts.POLICY_VERSION + "-next")
    query = "?collection_id=" + opened["collection_id"]
    current = await client.get(path, headers=as_user(OWNER))
    assert current.status_code == 200
    assert current.json()["state"] == "awaiting_preparation"
    assert current.json()["previously_revealed"] is True
    history = await client.get(path + "/history", headers=as_user(OWNER))
    assert history.status_code == 200
    assert history.headers["cache-control"] == "private, no-store"
    historical = next(
        row
        for row in history.json()["presentations"]
        if row["collection_id"] == opened["collection_id"]
    )
    assert historical["presentation_id"] == opened["presentation_id"]
    assert historical["is_current_policy"] is False
    assert historical["decision"] == saved.json()["decision"]
    exported = await client.get(path + "/export" + query, headers=as_user(OWNER))
    assert exported.status_code == 200
    historical_presentation = exported.json()["presentation"]
    assert historical_presentation["is_current_policy"] is False
    assert historical_presentation["collection_id"] == opened["collection_id"]
    assert historical_presentation["presentation_id"] == opened["presentation_id"]
    assert historical_presentation["decision"] == saved.json()["decision"]
    assert historical_presentation["candidates"] == saved.json()["candidates"]
    assert all(
        candidate["identity"]["evidence"]["files"]
        for candidate in historical_presentation["candidates"]
    )
    expected = scrubber_for_materials(state["materials"])[1]
    for response in (saved, replay, history, exported):
        assert expected not in response.text
        assert '"scrub_context"' not in response.text
    assert await renewal._frozen(session, opened["collection_id"]) == frozen


async def test_revocation_after_projection_still_withholds_identity_and_documents(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    tmp_path,
):
    """Revocation withholds identities and documents without changing history."""
    api_app.state.review_request_sessions = use_review_request_sessions(
        api_app, session
    )
    state = await renewal._current_cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        tmp_path,
    )
    opened = await renewal._open(client, state)
    await renewal._saved(client, state, opened)
    revealed = await client.get(state["path"], headers=as_user(OWNER))
    assert revealed.status_code == 200 and revealed.json()["revealed"]
    assert '"scrub_context"' not in revealed.text
    frozen = await renewal._frozen(session, opened["collection_id"])
    credential = await session.get(UserCredential, state["credential_id"])
    credential.revoked_at = datetime.now(UTC)
    await session.commit()
    candidate_id = opened["candidates"][0]["candidate_id"]
    for suffix in (
        "",
        "/export",
        "/reveal",
        f"/candidates/{candidate_id}/evidence",
        f"/candidates/{candidate_id}/documents/revised",
    ):
        response = await client.get(state["path"] + suffix, headers=as_user(OWNER))
        assert response.status_code == 409
        assert '"scrub_context"' not in response.text
    assert await renewal._frozen(session, opened["collection_id"]) == frozen
