"""Public review seam for immutable authoring revisions."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from ge_api.db.tables import Task
from ge_api.main import create_app
from ge_api.schemas import SubmissionCreate
from ge_api.testing import as_user


def test_submission_create_accepts_exactly_one_draft_revision_selector() -> None:
    revision_id = uuid4()
    draft_id = uuid4()

    draft = SubmissionCreate(draft_id=draft_id, expected_revision_id=revision_id)

    assert draft.task_id is None
    assert draft.expected_revision_id == revision_id
    with pytest.raises(ValidationError):
        SubmissionCreate()
    with pytest.raises(ValidationError):
        SubmissionCreate(
            task_id=uuid4(), draft_id=draft_id, expected_revision_id=revision_id
        )


def test_submission_detail_exposes_the_pinned_authoring_revision() -> None:
    """Review clients need the immutable draft identity before promotion."""
    from ge_api.schemas import SubmissionDetail

    assert "draft_revision" in SubmissionDetail.model_fields


def test_pinned_submission_asset_routes_have_frozen_openapi_shapes() -> None:
    paths = create_app().openapi()["paths"]

    assert paths["/review/submissions/{submission_id}/tree"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AuthoringTreeRead"
    }
    assert paths["/review/submissions/{submission_id}/files/{path}"]["get"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AuthoringFileRead"
    }
    for path in (
        "/review/submissions/{submission_id}/tree",
        "/review/submissions/{submission_id}/files/{path}",
    ):
        assert set(paths[path]["get"]["responses"]) == {
            "200",
            "401",
            "404",
            "422",
            "503",
        }
        assert paths[path]["get"]["responses"]["401"]["headers"] == {
            "WWW-Authenticate": {"schema": {"type": "string"}}
        }


async def test_missing_pinned_submission_assets_are_private_no_store(
    client, users
) -> None:
    response = await client.get(
        f"/review/submissions/{uuid4()}/tree", headers=as_user(users["contributor"])
    )

    assert response.status_code == 404
    assert response.json() == {
        "code": "authoring_not_found",
        "detail": "authoring resource not found",
        "current_revision_id": None,
    }
    assert response.headers["Cache-Control"] == "private, no-store"

    invalid = await client.get(
        "/review/submissions/not-a-uuid/tree?limit=0",
        headers=as_user(users["contributor"]),
    )
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "request_validation"


async def test_opening_an_unpassed_draft_submission_never_mints_a_task(
    client, session, users
) -> None:
    draft = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "review", "name": "unpassed-draft"},
    )
    assert draft.status_code == 200, draft.text

    response = await client.post(
        "/review/submissions",
        headers=as_user(users["contributor"]),
        json={
            "draft_id": draft.json()["draft_id"],
            "expected_revision_id": draft.json()["current"]["revision_id"],
        },
    )

    assert response.status_code == 409
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0
