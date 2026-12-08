"""Public review seam for immutable authoring revisions."""

from uuid import uuid4

import pytest
from openapi_contract_support import scoped_openapi
from pydantic import ValidationError

from ge_api.main import create_app
from ge_api.schemas import SubmissionCreate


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
    paths = scoped_openapi(
        create_app(),
        "/review/submissions/{submission_id}/tree",
        "/review/submissions/{submission_id}/files/{path}",
    )["paths"]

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
