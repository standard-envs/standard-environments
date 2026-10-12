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


async def test_owner_and_admin_read_exact_current_criteria_projection(
    client, session, users, bundle_storage
) -> None:
    draft = await _draft_with_rubric(session, bundle_storage)
    path = f"/drafts/{draft.draft_id}/criteria"

    owner = await client.get(path, headers=as_user(users["contributor"]))
    admin = await client.get(path, headers=as_user(users["admin"]))
    hidden = await client.get(path, headers=as_user(users["reviewer"]))

    assert owner.status_code == admin.status_code == 200, owner.text
    assert owner.json() == admin.json()
    assert owner.json()["revision_id"] == str(draft.current_revision_id)
    assert owner.json()["aggregation"] == "weighted_mean"
    assert owner.json()["rubric_documents"] == []
    criteria = {item["id"]: item for item in owner.json()["criteria"]}
    assert criteria["quality"] == {
        "id": "quality",
        "statement": "Output is correct",
        "kind": "judge",
        "path": "tests/quality/rubric.toml",
        "dimension": "quality",
        "function": "rk.llm_judge",
        "config": {
            "aggregation": "weighted_mean",
            "mode": "batched",
            "model": "claude-code",
        },
        "weight": 2.0,
        "rubric": {
            "type": "binary",
            "judge": "claude-code",
            "prompt": "Output is correct",
            "files": [],
            "negated": False,
            "optional": False,
        },
        "shared": False,
        "editable": True,
    }
    assert hidden.status_code == 404
    assert hidden.json()["code"] == "authoring_not_found"
    for response in (owner, admin, hidden):
        _assert_private(response)


async def test_update_and_remove_are_revision_fenced_and_return_new_projection(
    client, session, users, bundle_storage
) -> None:
    draft = await _draft_with_rubric(session, bundle_storage)
    path = f"/drafts/{draft.draft_id}/criteria/quality"
    headers = as_user(users["contributor"])
    request = {
        "expected_revision_id": str(draft.current_revision_id),
        "statement": "Output is exact",
        "weight": 3.0,
    }

    updated = await client.patch(path, headers=headers, json=request)
    stale = await client.patch(path, headers=headers, json=request)
    removed = await client.delete(
        f"{path}?expected_revision_id={updated.json()['revision_id']}",
        headers=headers,
    )

    assert updated.status_code == 200, updated.text
    criterion = next(
        item for item in updated.json()["criteria"] if item["id"] == "quality"
    )
    assert criterion["statement"] == "Output is exact"
    assert criterion["weight"] == 3.0
    assert updated.json()["revision_id"] != str(draft.current_revision_id)
    assert stale.status_code == 409
    assert stale.json()["current_revision_id"] == updated.json()["revision_id"]
    assert removed.status_code == 200, removed.text
    assert "quality" not in {item["id"] for item in removed.json()["criteria"]}
    for response in (updated, stale, removed):
        _assert_private(response)


async def test_invalid_or_hidden_criterion_mutations_make_no_revision(
    client, session, users, bundle_storage
) -> None:
    draft = await _draft_with_rubric(session, bundle_storage)
    path = f"/drafts/{draft.draft_id}/criteria/quality"
    request = {
        "expected_revision_id": str(draft.current_revision_id),
        "statement": "must stay private",
    }

    hidden = await client.patch(path, headers=as_user(users["reviewer"]), json=request)
    empty = await client.patch(
        path,
        headers=as_user(users["contributor"]),
        json={"expected_revision_id": str(draft.current_revision_id)},
    )
    current = await client.get(
        f"/drafts/{draft.draft_id}/criteria",
        headers=as_user(users["contributor"]),
    )

    assert hidden.status_code == 404
    assert empty.status_code == 422
    assert empty.json()["code"] == "request_validation"
    assert current.json()["revision_id"] == str(draft.current_revision_id)
    assert (
        next(item for item in current.json()["criteria"] if item["id"] == "quality")[
            "statement"
        ]
        == "Output is correct"
    )
    for response in (hidden, empty, current):
        _assert_private(response)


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
