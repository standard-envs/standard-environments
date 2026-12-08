"""HTTP contract for private, bundle-native authoring drafts.

These tests use the real ASGI application, PostgreSQL schema, transactional
authoring service, and layered filesystem CAS.  This slice intentionally stops
before finalization: API writes may append draft revisions but never mint or
mutate an immutable ``Task``.
"""

from __future__ import annotations

from openapi_contract_support import scoped_openapi

from ge_api.main import create_app
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


def test_every_authoring_operation_documents_its_authentication_error() -> None:
    document = scoped_openapi(
        create_app(),
        "/tasks/{task_id}/drafts",
        "/drafts/{draft_id}",
        "/drafts/{draft_id}/tree",
        "/drafts/{draft_id}/files/{path}",
    )
    operations = (
        document["paths"]["/tasks/{task_id}/drafts"]["post"],
        document["paths"]["/drafts/{draft_id}"]["get"],
        document["paths"]["/drafts/{draft_id}/tree"]["get"],
        document["paths"]["/drafts/{draft_id}/files/{path}"]["get"],
        document["paths"]["/drafts/{draft_id}/files/{path}"]["put"],
    )
    schema_ref = "#/components/schemas/AuthenticationErrorRead"

    for operation in operations:
        response = operation["responses"]["401"]
        assert response["content"]["application/json"]["schema"] == {"$ref": schema_ref}
        assert response["headers"]["WWW-Authenticate"]["schema"] == {"type": "string"}

    schema = document["components"]["schemas"]["AuthenticationErrorRead"]
    assert schema["required"] == ["detail"]
    assert schema["properties"]["detail"]["type"] == "string"


def _assert_private(response) -> None:
    assert response.headers["cache-control"] == "private, no-store"
    vary = {
        item.strip().lower()
        for item in response.headers["vary"].split(",")
        if item.strip()
    }
    assert "x-dev-user" in vary
