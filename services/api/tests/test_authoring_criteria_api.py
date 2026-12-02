"""HTTP contract for revision-fenced RewardKit draft criteria."""

from __future__ import annotations

from ge_api.main import create_app
from ge_api.services.authoring import create_or_resume_new_draft, write_draft_file
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


def _assert_private(response) -> None:
    assert response.headers["cache-control"] == "private, no-store"
    assert "x-dev-user" in response.headers["vary"].lower()


async def _draft_with_rubric(session, storage):
    draft = await create_or_resume_new_draft(
        session, storage, OWNER, org="acme", name="criteria-api"
    )
    return await write_draft_file(
        session,
        storage,
        OWNER,
        draft.draft_id,
        "tests/quality/rubric.toml",
        """[judge]
judge = "claude-code"

[[criterion]]
id = "quality"
description = "Output is correct"
weight = 2.0
""",
        expected_revision=draft.current_revision_id,
    )








def test_criteria_operations_document_private_typed_contract() -> None:
    document = create_app().openapi()
    path = document["paths"]["/drafts/{draft_id}/criteria"]
    item = document["paths"]["/drafts/{draft_id}/criteria/{criterion_id}"]
    operations = (path["get"], item["patch"], item["delete"])

    for operation in operations:
        assert operation["responses"]["401"]["content"]["application/json"][
            "schema"
        ] == {"$ref": "#/components/schemas/AuthenticationErrorRead"}
        assert operation["responses"]["404"]["content"]["application/json"][
            "schema"
        ] == {"$ref": "#/components/schemas/AuthoringErrorRead"}
        assert operation["responses"]["200"]["content"]["application/json"][
            "schema"
        ] == {"$ref": "#/components/schemas/DraftCriteriaRead"}
    assert "version" in document["components"]["schemas"]["TaskRead"]["required"]
