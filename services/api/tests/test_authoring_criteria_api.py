"""HTTP contract for revision-fenced RewardKit draft criteria."""

from __future__ import annotations

from openapi_contract_support import scoped_openapi

from ge_api.main import create_app
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


def _assert_private(response) -> None:
    assert response.headers["cache-control"] == "private, no-store"
    assert "x-dev-user" in response.headers["vary"].lower()


def test_criteria_operations_document_private_typed_contract() -> None:
    document = scoped_openapi(
        create_app(),
        "/drafts/{draft_id}/criteria",
        "/drafts/{draft_id}/criteria/{criterion_id}",
        "/tasks/{task_id}",
    )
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
