"""Public API contract for gating one exact private draft revision.

Draft gating is revision-fenced and never promotes authoring state into the
immutable task index.  Both write and read paths are owner/admin-only, and the
read path keeps old revision evidence addressable after the draft moves on.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionGateResult,
    JobSubmission,
    Task,
    TaskDraft,
    UserCredential,
    ValidityGateRun,
)
from ge_api.deps import get_api_config, get_object_storage
from ge_api.main import create_app
from ge_api.settings import ApiSettings
from ge_api.testing import as_user
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.task import GateRung
from ge_core.ports.runner import RunStatus


def _assert_private(response) -> None:
    assert response.headers["cache-control"] == "private, no-store"
    vary = {
        item.strip().lower()
        for item in response.headers["vary"].split(",")
        if item.strip()
    }
    assert "x-dev-user" in vary


async def _create_draft(client, users, *, name: str) -> dict:
    response = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "api", "name": name},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _gate_request(revision_id: str) -> dict:
    return {
        "expected_revision_id": revision_id,
        "estimated_usd": 0.0,
        "quality_estimated_usd": 0.0,
    }


async def _quality_credential(session, users) -> UserCredential:
    credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="quality-api",
        secret_ref=f"test:quality-api-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(credential)
    await session.flush()
    return credential


async def _gate_row_counts(session) -> tuple[int, int, int]:
    return (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
        or 0,
        await session.scalar(sa.select(sa.func.count()).select_from(ValidityGateRun))
        or 0,
        await session.scalar(
            sa.select(sa.func.count()).select_from(DraftRevisionGateResult)
        )
        or 0,
    )


def test_openapi_pins_draft_gate_operations_statuses_and_schemas() -> None:
    document = create_app().openapi()
    post_path = "/drafts/{draft_id}/gate"
    get_path = "/drafts/{draft_id}/revisions/{revision_id}/gate"

    assert post_path in document["paths"], "draft gate POST contract is missing"
    assert get_path in document["paths"], "exact revision gate GET contract is missing"

    post = document["paths"][post_path]["post"]
    assert post["operationId"] == "createDraftGateRun"
    assert post["requestBody"]["required"] is True
    assert post["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DraftGateRunRequest"
    }
    assert post["responses"]["202"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DraftGateRunRead"
    }
    assert {"401", "404", "409", "422"}.issubset(post["responses"])

    request_schema = document["components"]["schemas"]["DraftGateRunRequest"]
    assert "expected_revision_id" in request_schema["required"]
    assert request_schema["properties"]["expected_revision_id"]["format"] == "uuid"
    assert "quality_estimated_usd" in request_schema["properties"]
    assert "max_estimated_usd" in request_schema["properties"]

    queued_schema = document["components"]["schemas"]["DraftGateRunRead"]
    assert {
        "job_id",
        "draft_id",
        "revision_id",
        "digest",
        "kind",
        "status",
        "estimated_usd",
        "quality_estimated_usd",
        "env",
    }.issubset(queued_schema["properties"])

    get = document["paths"][get_path]["get"]
    assert get["operationId"] == "getDraftRevisionGate"
    assert get["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DraftRevisionGateRead"
    }
    assert {"401", "404", "409", "422"}.issubset(get["responses"])
    read_schema = document["components"]["schemas"]["DraftRevisionGateRead"]
    assert {
        "active_job_id",
        "active_job_status",
        "active_live_trial_ids",
        "draft_id",
        "estimated_usd",
        "revision_id",
        "sequence",
        "manifest_digest",
        "harbor_digest",
        "validity_gate",
    }.issubset(read_schema["properties"])
    gate_schema = document["components"]["schemas"]["DraftValidityGateRead"]
    assert {"quality_check_job_id", "quality_check_status"}.issubset(
        gate_schema["properties"]
    )


async def test_post_requires_an_expected_revision_without_writing(
    client, session, users
) -> None:
    draft = await _create_draft(client, users, name="required-revision")

    response = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json={"estimated_usd": 0.0},
    )

    assert response.status_code == 422
    assert response.json() == {
        "code": "request_validation",
        "detail": "request validation failed",
        "current_revision_id": None,
    }
    _assert_private(response)
    assert await _gate_row_counts(session) == (0, 0, 0)


@pytest.mark.parametrize("policy", ["owner_keys_required", "platform_required"])
async def test_owner_keys_required_is_private_and_writes_nothing(
    client, session, users, policy: str
) -> None:
    """The old spelling `platform_required` still means the same policy."""
    draft = await _create_draft(client, users, name="owner-keys-private")
    request = {
        **_gate_request(draft["current"]["revision_id"]),
        "credential_policy": policy,
    }

    hidden = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["reviewer"]),
        json=request,
    )
    owner = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json=request,
    )

    assert hidden.status_code == 404
    assert hidden.json()["code"] == "authoring_not_found"
    assert owner.status_code == 503
    assert owner.json()["code"] == "platform_revalidation_unavailable"
    assert "owner's keys" in owner.json()["detail"]
    assert "platform" not in owner.json()["detail"].lower()
    for response in (hidden, owner):
        _assert_private(response)
    assert await _gate_row_counts(session) == (0, 0, 0)


async def test_auto_policy_without_a_claude_credential_refuses_before_queueing(
    client, session, users
) -> None:
    draft = await _create_draft(client, users, name="quality-credential-required")

    response = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json=_gate_request(draft["current"]["revision_id"]),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "credential_conflict"
    assert "claude-code credential" in response.json()["detail"]
    _assert_private(response)
    assert await _gate_row_counts(session) == (0, 0, 0)


async def test_post_seeds_the_exact_revision_and_idempotently_queues_no_task(
    client, session, users
) -> None:
    draft = await _create_draft(client, users, name="exact-enqueue")
    revision_id = draft["current"]["revision_id"]
    credential = await _quality_credential(session, users)
    path = f"/drafts/{draft['draft_id']}/gate"
    request = {
        **_gate_request(revision_id),
        "estimated_usd": 0.2,
        "quality_estimated_usd": 0.3,
        "credential_id": str(credential.credential_id),
    }

    first = await client.post(path, headers=as_user(users["contributor"]), json=request)
    second = await client.post(
        path, headers=as_user(users["contributor"]), json=request
    )

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert second.json() == first.json()
    payload = first.json()
    assert payload == {
        "job_id": payload["job_id"],
        "draft_id": draft["draft_id"],
        "revision_id": revision_id,
        "digest": draft["current"]["harbor_digest"],
        "kind": "validity_gate",
        "status": "pending",
        "estimated_usd": 0.55,
        "quality_estimated_usd": 0.3,
        "env": {},
    }
    for response in (first, second):
        _assert_private(response)

    job_id = UUID(payload["job_id"])
    run = await session.get(ValidityGateRun, job_id)
    projection = await session.get(DraftRevisionGateResult, UUID(revision_id))
    assert run is not None
    assert run.task_id is None
    assert str(run.draft_revision_id) == revision_id
    assert run.digest == draft["current"]["harbor_digest"]
    assert run.quality_estimated_usd == 0.3
    assert projection is not None
    assert projection.digest == draft["current"]["harbor_digest"]
    assert projection.quality_check_passed is False
    assert await _gate_row_counts(session) == (1, 1, 1)
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0

    read_path = f"/drafts/{draft['draft_id']}/revisions/{revision_id}/gate"
    active = await client.get(read_path, headers=as_user(users["contributor"]))
    assert active.status_code == 200, active.text
    assert active.json()["estimated_usd"] == 0.5
    assert active.json()["active_job_id"] == payload["job_id"]
    assert active.json()["active_job_status"] == "pending"

    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status = RunStatus.SUCCEEDED
    await session.flush()
    terminal = await client.get(read_path, headers=as_user(users["contributor"]))
    assert terminal.status_code == 200, terminal.text
    assert terminal.json()["active_job_id"] is None
    assert terminal.json()["active_job_status"] is None


@pytest.mark.parametrize(
    ("selector", "code"),
    [(None, 202), ("claude-code", 409)],
    ids=["no_selector", "named_selector"],
)
async def test_a_draft_gate_takes_a_google_judge_key_only_with_no_judge_selector(
    client, session, users, selector, code
) -> None:
    """The draft gate reads its env for the quality check's judge selection, so a
    Google key judges the task's own judge and is refused beside a named selector."""
    draft = await _create_draft(client, users, name=f"google-judge-{code}")
    quality = await _quality_credential(session, users)
    google = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.API_KEY,
        label="gemini",
        secret_ref=f"test:gemini-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(google)
    await session.flush()
    request = {
        **_gate_request(draft["current"]["revision_id"]),
        "credential_id": str(quality.credential_id),
        "judge_credential_id": str(google.credential_id),
    }
    if selector:
        request["env"] = {"REWARDKIT_JUDGE": selector}

    response = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json=request,
    )

    assert response.status_code == code, response.text
    if code == 409:
        assert (
            "can judge only when the job names no judge selector"
            in (response.json()["detail"])
        )
        assert await _gate_row_counts(session) == (0, 0, 0)
    else:
        job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
        assert job is not None
        assert job.credential_for(CredentialRole.JUDGE) == google.credential_id


async def test_a_judge_naming_no_level_gates_at_its_default_and_replays(
    client, session, users
) -> None:
    """A draft gate fills its judge's `medium` as a launch does, and a repeat naming
    no level replays the active quality check rather than reading as a new intent."""
    from ge_api.db.tables import DraftQualityCheckRun
    from ge_api.services.gate import GATE_KIND, _enqueue_oracle_rung, _GateSubject
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    judge = {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.4"}
    draft = await _create_draft(client, users, name="judge-default-level")
    revision_id = draft["current"]["revision_id"]
    credential = await _quality_credential(session, users)
    path = f"/drafts/{draft['draft_id']}/gate"
    request = {
        **_gate_request(revision_id),
        "credential_id": str(credential.credential_id),
        "env": judge,
    }

    first = await client.post(path, headers=as_user(users["contributor"]), json=request)
    assert first.status_code == 202, first.text
    assert first.json()["env"] == {**judge, "CODEX_MODEL_EFFORT": "medium"}

    # The ladder moves on as the worker drives it: a clean nop chains the oracle,
    # and the oracle's quality child is now the active check.
    nop = await session.get(JobSubmission, UUID(first.json()["job_id"]))
    nop_run = await session.get(ValidityGateRun, UUID(first.json()["job_id"]))
    revision = await session.get(DraftRevision, UUID(revision_id))
    assert nop is not None and nop_run is not None and revision is not None
    nop.status = RunStatus.SUCCEEDED
    subject = _GateSubject(
        task_id=None,
        draft_revision_id=revision.revision_id,
        digest=revision.harbor_digest,
        archive_digest=revision.manifest_digest,
        org=draft["org"],
        name=draft["name"],
    )
    oracle = await _enqueue_oracle_rung(
        session, nop_run, subject, nop, meter=NoopCostMeter(MeterSettings())
    )
    oracle.job.status = RunStatus.SUCCEEDED
    # As `draft_quality` writes the child: a gate job with no env rows of its own.
    quality = JobSubmission(
        kind=GATE_KIND, harbor_job_config={}, status=RunStatus.PENDING, env=[]
    )
    session.add(quality)
    await session.flush()
    session.add(
        DraftQualityCheckRun(
            job_id=quality.job_id,
            revision_id=revision.revision_id,
            digest=revision.harbor_digest,
            predecessor_oracle_job_id=oracle.job.job_id,
            harbor_version="fixture",
            agent="fixture",
            model="fixture",
            rubric_digest=revision.harbor_digest,
            prompt_digest=revision.harbor_digest,
            output_digest=revision.harbor_digest,
        )
    )
    await session.flush()

    repeat = await client.post(
        path, headers=as_user(users["contributor"]), json=request
    )
    assert repeat.status_code == 202, repeat.text
    assert repeat.json()["job_id"] == str(quality.job_id)


async def test_stale_post_returns_the_winning_revision_and_writes_nothing(
    client, session, users
) -> None:
    draft = await _create_draft(client, users, name="stale-post")
    original_revision = draft["current"]["revision_id"]
    edited = await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": original_revision,
            "content": "a newer revision won\n",
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["current"]["revision_id"] != original_revision
    before = await _gate_row_counts(session)

    response = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json=_gate_request(original_revision),
    )

    assert response.status_code == 409
    assert response.json() == {
        "code": "revision_conflict",
        "detail": "draft changed since it was read; reload before gating",
        "current_revision_id": edited.json()["current"]["revision_id"],
    }
    _assert_private(response)
    assert await _gate_row_counts(session) == before == (0, 0, 0)


async def test_exact_gate_read_quotes_the_same_server_defaults_post_enforces(
    api_app,
    client,
    session,
    users,
) -> None:
    settings = ApiSettings(
        gate_estimated_usd=0.31,
        gate_quality_estimated_usd=0.22,
    )
    api_app.dependency_overrides[get_api_config] = lambda: settings
    draft = await _create_draft(client, users, name="configured-gate-estimate")
    credential = await _quality_credential(session, users)
    revision_id = draft["current"]["revision_id"]
    read_path = f"/drafts/{draft['draft_id']}/revisions/{revision_id}/gate"

    quote = await client.get(read_path, headers=as_user(users["contributor"]))
    queued = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": revision_id,
            "credential_id": str(credential.credential_id),
        },
    )

    assert quote.status_code == 200, quote.text
    assert quote.json()["estimated_usd"] == 0.53
    assert queued.status_code == 202, queued.text
    assert queued.json()["estimated_usd"] == 0.53
    assert queued.json()["quality_estimated_usd"] == 0.22
    job = await session.get(JobSubmission, UUID(queued.json()["job_id"]))
    run = await session.get(ValidityGateRun, UUID(queued.json()["job_id"]))
    assert job is not None and job.estimated_usd == 0.53
    assert run is not None and run.quality_estimated_usd == 0.22


async def test_gate_preflight_max_refuses_upward_drift_and_understated_overrides(
    api_app,
    client,
    session,
    users,
) -> None:
    api_app.dependency_overrides[get_api_config] = lambda: ApiSettings(
        gate_estimated_usd=0.31,
        gate_quality_estimated_usd=0.22,
    )
    draft = await _create_draft(client, users, name="preflight-drift")
    credential = await _quality_credential(session, users)

    response = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "credential_id": str(credential.credential_id),
            "estimated_usd": 0.0,
            "quality_estimated_usd": 0.0,
            "max_estimated_usd": 0.5,
        },
    )

    assert response.status_code == 409
    assert response.json()["code"] == "gate_run_refused"
    assert "preflight" in response.json()["detail"]
    assert await _gate_row_counts(session) == (0, 0, 0)


async def test_exact_gate_read_fails_closed_on_multiple_active_stages(
    client, session, users
) -> None:
    draft = await _create_draft(client, users, name="duplicate-active-gate")
    credential = await _quality_credential(session, users)
    queued = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json={
            **_gate_request(draft["current"]["revision_id"]),
            "credential_id": str(credential.credential_id),
        },
    )
    assert queued.status_code == 202, queued.text

    duplicate = JobSubmission(
        kind="validity_gate",
        submitted_by=users["contributor"],
        status=RunStatus.PENDING,
        environment="docker",
        harbor_job_config={},
        estimated_usd=0.0,
    )
    session.add(duplicate)
    await session.flush()
    session.add(
        ValidityGateRun(
            job_id=duplicate.job_id,
            task_id=None,
            draft_revision_id=UUID(draft["current"]["revision_id"]),
            digest=draft["current"]["harbor_digest"],
            quality_estimated_usd=0.0,
            rung=GateRung.NOP,
            oracle_authorized=False,
        )
    )
    await session.flush()

    response = await client.get(
        f"/drafts/{draft['draft_id']}/revisions/{draft['current']['revision_id']}/gate",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "authoring_conflict"
    assert response.json()["detail"] == (
        "multiple active gate jobs exist for this draft revision"
    )
    _assert_private(response)


async def test_exact_historical_read_survives_edit_and_is_private_to_owner_or_admin(
    client, session, users
) -> None:
    draft = await _create_draft(client, users, name="historical-read")
    original = draft["current"]
    credential = await _quality_credential(session, users)
    queued = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json={
            **_gate_request(original["revision_id"]),
            "credential_id": str(credential.credential_id),
        },
    )
    assert queued.status_code == 202, queued.text
    edited = await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": original["revision_id"],
            "content": "the draft moved on after gating\n",
        },
    )
    assert edited.status_code == 200, edited.text
    current = edited.json()["current"]
    old_path = f"/drafts/{draft['draft_id']}/revisions/{original['revision_id']}/gate"
    current_path = (
        f"/drafts/{draft['draft_id']}/revisions/{current['revision_id']}/gate"
    )

    hidden = await client.get(old_path, headers=as_user(users["reviewer"]))
    owner = await client.get(old_path, headers=as_user(users["contributor"]))
    admin = await client.get(old_path, headers=as_user(users["admin"]))
    current_read = await client.get(current_path, headers=as_user(users["contributor"]))

    assert hidden.status_code == 404
    assert hidden.json()["code"] == "authoring_not_found"
    assert owner.status_code == 200, owner.text
    assert admin.status_code == 200, admin.text
    assert admin.json() == owner.json()
    payload = owner.json()
    assert payload["draft_id"] == draft["draft_id"]
    assert payload["revision_id"] == original["revision_id"]
    assert payload["sequence"] == original["sequence"]
    assert payload["manifest_digest"] == original["manifest_digest"]
    assert payload["harbor_digest"] == original["harbor_digest"]
    gate = payload["validity_gate"]
    assert gate["revision_id"] == original["revision_id"]
    assert gate["digest"] == original["harbor_digest"]
    assert gate["quality_check_passed"] is False
    assert gate["quality_check_job_id"] is None
    assert gate["quality_check_status"] is None
    assert gate["checked_at"] is None
    assert gate["outcome"] == "not_run"
    assert gate["schema_diagnostics"] == []
    assert {"gate_error_detail", "quality_check_notes"}.isdisjoint(gate)
    assert current_read.status_code == 200, current_read.text
    assert current_read.json()["revision_id"] == current["revision_id"]
    assert current_read.json()["validity_gate"] is None
    for response in (hidden, owner, admin, current_read):
        _assert_private(response)


async def test_corrupt_materialised_revision_is_refused_without_enqueue(
    client, api_app, session, users, bundle_storage
) -> None:
    """Corrupt materialised revision is refused without enqueue."""
    draft = await _create_draft(client, users, name="corrupt-materialise")
    credential = await _quality_credential(session, users)

    class _CorruptingStorage:
        """The real store, with each revision file's bytes replaced on read."""

        def __getattr__(self, name: str):
            return getattr(bundle_storage, name)

        async def get_bytes(self, digest: str) -> bytes:
            data = await bundle_storage.get_bytes(digest)
            return data if data.startswith(b"{") else b"different bytes\n"

        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            """Return manifests as stored and other objects corrupted."""
            data = await bundle_storage.get_prefix(digest, max_bytes)
            if max_bytes == 1 or data.startswith(b"{"):
                return data
            return b"different bytes\n"

    api_app.dependency_overrides[get_object_storage] = lambda: _CorruptingStorage()

    response = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json={
            **_gate_request(draft["current"]["revision_id"]),
            "credential_id": str(credential.credential_id),
        },
    )

    assert response.status_code == 409
    assert response.json()["code"] == "authoring_conflict"
    assert "digest" in response.json()["detail"]
    _assert_private(response)
    assert await _gate_row_counts(session) == (0, 0, 0)


async def test_manifest_identity_mismatch_is_refused_without_enqueue(
    client, session, users
) -> None:
    source = await _create_draft(client, users, name="source-identity")
    credential = await _quality_credential(session, users)
    source_revision = source["current"]
    draft_id, revision_id = uuid4(), uuid4()
    session.add_all(
        [
            TaskDraft(
                draft_id=draft_id,
                contributor_id=users["contributor"],
                org="api",
                name="database-identity",
                base_task_id=None,
                current_revision_id=revision_id,
            ),
            DraftRevision(
                revision_id=revision_id,
                draft_id=draft_id,
                parent_revision_id=None,
                sequence=1,
                manifest_digest=source_revision["manifest_digest"],
                harbor_digest=source_revision["harbor_digest"],
                created_by=users["contributor"],
            ),
        ]
    )
    await session.flush()

    response = await client.post(
        f"/drafts/{draft_id}/gate",
        headers=as_user(users["contributor"]),
        json={
            **_gate_request(str(revision_id)),
            "credential_id": str(credential.credential_id),
        },
    )

    assert response.status_code == 409
    assert response.json()["code"] == "authoring_conflict"
    assert "identity" in response.json()["detail"]
    _assert_private(response)
    assert await _gate_row_counts(session) == (0, 0, 0)


async def test_a_draft_gate_is_refused_on_a_deployment_without_its_lane(
    client, api_app, session, users
) -> None:
    """Second review P2: a hosted draft gate queued on docker and hung PENDING."""
    from ge_api.testing import allow_only_lanes

    draft = await _create_draft(client, users, name="lane-refused")
    credential = await _quality_credential(session, users)
    allow_only_lanes(api_app, "gcpbatch")

    response = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=as_user(users["contributor"]),
        json={
            **_gate_request(draft["current"]["revision_id"]),
            "credential_id": str(credential.credential_id),
        },
    )

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "lane_refused"
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(ValidityGateRun))
        == 0
    )
