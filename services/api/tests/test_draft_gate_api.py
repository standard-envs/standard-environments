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




























