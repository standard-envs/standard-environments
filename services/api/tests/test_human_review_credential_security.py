"""Run-specific scrubbing of prepared review documents over retained bundles."""

import base64
import hashlib
import json
import re
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
import test_human_reviews as cohorts
from human_review_artifact_fixtures import (
    bundle,
    descriptor,
    prepare_as_worker,
    resolved,
    review_session_factory,
    use_review_request_sessions,
)

from ge_api.db.tables import JobSubmission, Trial, UserCredential
from ge_api.services import human_review_artifacts as artifacts
from ge_api.services import job_logs
from ge_api.services.job_log_redaction import JobLogRedactionUnavailable
from ge_api.testing import as_user
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.secrets import SecretNotFound

_OPAQUE = "fixtureOpaqueCredential-Z7a9q2D4m6R8"
_AUTH_LEAF = "fixtureAuthRefresh-Q8w7E6r5T4y3U2"
_MATERIALS = [_OPAQUE, json.dumps({"tokens": {"refresh_token": _AUTH_LEAF}})]


class _Vault:
    """Serve only synthetic material through the production secret-store protocol."""

    def __init__(self):
        """Retain synthetic refs for the focused regrade test."""
        self.materials = {}

    async def put(self, secret):
        """Create an opaque reference without any external secret service."""
        reference = "fixture:" + str(uuid4())
        self.materials[reference] = secret
        return reference

    async def get(self, reference):
        """Return the exact current material or its canonical unavailable condition."""
        if reference not in self.materials:
            raise SecretNotFound(reference)
        return self.materials[reference]


def _credential(reference, material, kind=CredentialKind.OAUTH_SUBSCRIPTION):
    """Use normal vault metadata for a run's registered credential."""
    return UserCredential(
        user_id=cohorts.OWNER,
        provider=CredentialProvider.OPENAI,
        kind=kind,
        label="synthetic_regrade",
        secret_ref=reference,
        fingerprint=hashlib.sha256(material.encode()).hexdigest()[:32],
        hint="synthetic",
    )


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
        r"data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)", document.text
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
    assert editor_document.status_code == 200
    assert "data:image/svg+xml;base64," in editor_document.text
    assert (
        _OPAQUE not in editor_document.text and _AUTH_LEAF not in editor_document.text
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
    assert len(state["calls"]) == calls_before_denial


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
    prepared = await prepare_as_worker(client, group_id, task_id, cohorts.OWNER)
    assert prepared["state"] == "insufficient_eligible_outputs"
    assert _OPAQUE not in str(prepared)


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
    from uuid import UUID

    from test_additional_gradings import JUDGE_A, _finish
    from test_jobs_api import _failed_grading_source

    from ge_api.db.tables import (
        JobCredential,
        JobEnv,
        RunGroupAttemptCurrentExecution,
        TrialReward,
    )
    from ge_api.services.bundles import ingest_bundle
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
            "label": "lineage_judge",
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
        scrubber = await artifacts.review_scrubber(
            request_session, vault, graded.job_id
        )
        loads: list[object] = []
        session_get = request_session.get

        async def counted(entity, ident, **options):
            """Record each job row the scrubber loads."""
            loads.append(ident)
            return await session_get(entity, ident, **options)

        request_session.get = counted  # type: ignore[method-assign]
        run = await job_logs.run_scrubber(request_session, vault, graded.job_id)
        request_session.get = session_get  # type: ignore[method-assign]
        # One load per run: the regrade, then its source agent run.
        assert loads[:2] == [graded.job_id, source.job_id]
        assert loads.count(graded.job_id) == 1
        prepared = await artifacts.prepare_trial_review_artifacts(
            request_session,
            principal,
            graded.trial_id,
            descriptor(),
            scrubber=scrubber,
            storage=bundle_storage,
        )
    assert prepared is not None
    payload = json.dumps(prepared.model_dump(mode="json"))
    assert source_secret not in payload and grader_secret not in payload
    # The file routes mask with the run's scrubber alone, and a
    # regrade serves the files its source agent run wrote.
    assert run is not None
    served = run(f"agent {source_secret} judge {grader_secret}")
    assert source_secret not in served and grader_secret not in served
    assert "Safe control" in prepared.documents["revised"]
    assert (
        prepared.files["after.htm"].raw_sha256
        == hashlib.sha256(source_bytes["after"]).hexdigest()
    )
    assert (
        prepared.files["after.htm"].raw_sha256
        == hashlib.sha256((output / "after.htm").read_bytes()).hexdigest()
    )
    # Revoking the source run's credential must not hide the regrade's files;
    # the scrubber keeps masking remaining live keys and shape patterns.
    source_credential.revoked_at = datetime.now(UTC)
    await session.commit()
    async with review_session_factory(session.bind)() as request_session:
        after_revoke = await job_logs.run_scrubber(
            request_session, vault, graded.job_id
        )
    assert after_revoke is not None
    assert grader_secret not in after_revoke(f"judge {grader_secret}")
    listing = await client.get(
        f"/trials/{graded.trial_id}/files", headers=as_user(caller)
    )
    assert listing.status_code == 200, listing.text
