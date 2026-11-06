"""Audience and collection-boundary regressions for documentation APIs."""

import pytest
from test_docs_pages import ADMIN, READER, block, create, edit, publish
from test_docs_pages import authenticated_requests_only as authenticated_requests_only

from ge_api.testing import statement_log


async def test_explicit_draft_comment_is_private_when_pointers_match(client, users):
    """Operators may create a private root even immediately after publication."""
    page = await create(client)
    await publish(client, page)
    path = f"/docs/pages/{page['id']}/comments"
    body = {"revision_id": page["revision_id"], "body": "Operator-only concern"}
    denied = await client.post(path + "?view=draft", headers=READER, json=body)
    assert denied.status_code == 403
    response = await client.post(path + "?view=draft", headers=ADMIN, json=body)
    assert response.status_code == 200 and response.json()["public"] is False
    root = response.json()
    reply = await client.post(
        path + "?view=draft",
        headers=ADMIN,
        json={
            "revision_id": root["revision_id"],
            "parent_id": root["id"],
            "body": "Private reply",
        },
    )
    assert reply.status_code == 200 and reply.json()["public"] is False
    public = await client.post(
        path, headers=ADMIN, json={**body, "body": "Public by default"}
    )
    assert public.status_code == 200 and public.json()["public"] is True
    public_reply = await client.post(
        path + "?view=published",
        headers=ADMIN,
        json={
            "revision_id": public.json()["revision_id"],
            "parent_id": public.json()["id"],
            "body": "Public reply",
        },
    )
    assert public_reply.status_code == 200 and public_reply.json()["public"] is True
    denied_reply = await client.post(
        path + "?view=draft",
        headers=READER,
        json={
            "revision_id": public.json()["revision_id"],
            "parent_id": public.json()["id"],
            "body": "Denied reply",
        },
    )
    assert denied_reply.status_code == 403
    visible = (await client.get(path, headers=READER)).json()["items"]
    assert {item["body"] for item in visible} == {"Public by default", "Public reply"}


@pytest.mark.parametrize("kind", ["insert", "new_page"])
async def test_explicit_draft_proposals_are_private(client, users, kind):
    """An operator's explicit draft suggestion remains hidden from readers."""
    page = await create(client)
    await publish(client, page)
    body = {"kind": kind, "blocks": [block("Suggestion", "suggested")]}
    if kind == "insert":
        body.update(
            page_id=page["id"],
            base_revision_id=page["revision_id"],
            target_block_id="intro",
        )
    else:
        body.update(title="New guide", slug="new-guide")
    denied = await client.post("/docs/proposals?view=draft", headers=READER, json=body)
    assert denied.status_code == 403
    response = await client.post("/docs/proposals?view=draft", headers=ADMIN, json=body)
    assert response.status_code == 200, response.text
    public = (await client.get("/docs/proposals", headers=READER)).json()
    assert public["items"] == []
    private = (await client.get("/docs/proposals", headers=ADMIN)).json()
    assert [item["id"] for item in private["items"]] == [response.json()["id"]]


async def test_explicit_published_view_rejects_draft_base(client, users):
    """An explicit public audience cannot label an unpublished base public."""
    page = await create(client)
    await publish(client, page)
    draft = await edit(client, page, blocks=[block("Private draft")])
    comment = await client.post(
        f"/docs/pages/{page['id']}/comments?view=published",
        headers=ADMIN,
        json={"revision_id": draft["revision_id"], "body": "Must stay private"},
    )
    assert comment.status_code == 409
    proposal = await client.post(
        "/docs/proposals?view=published",
        headers=ADMIN,
        json={
            "kind": "insert",
            "page_id": page["id"],
            "base_revision_id": draft["revision_id"],
            "target_block_id": "intro",
            "blocks": [block("Suggestion", "suggested")],
        },
    )
    assert proposal.status_code == 409
    comment = await client.post(
        f"/docs/pages/{page['id']}/comments?view=draft",
        headers=ADMIN,
        json={"revision_id": page["revision_id"], "body": "Stale draft"},
    )
    assert comment.status_code == 409
    proposal = await client.post(
        "/docs/proposals?view=draft",
        headers=ADMIN,
        json={
            "kind": "insert",
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "target_block_id": "intro",
            "blocks": [block("Suggestion", "suggested")],
        },
    )
    assert proposal.status_code == 409


async def test_page_level_queue_skips_revision_rows(client, users, session):
    """Page-level anchors need no revision bodies to report their status."""
    page = await create(client)
    response = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=ADMIN,
        json={"revision_id": page["revision_id"], "body": "Page comment"},
    )
    assert response.status_code == 200
    with statement_log(session) as statements:
        queue = await client.get("/docs/comments", headers=ADMIN)
    assert queue.status_code == 200
    assert [
        (item["body"], item["anchor_status"]) for item in queue.json()["items"]
    ] == [("Page comment", "current")]
    assert not any("FROM doc_revisions" in statement for statement in statements)


@pytest.mark.parametrize("offset", [100_001, 2**63 - 1])
async def test_document_collections_accept_postgres_bigint_offsets(
    client, users, offset
):
    """Collection offsets reach past the old cap through PostgreSQL's bigint limit."""
    page = await create(client)
    await publish(client, page)
    for path in (
        "/docs/pages",
        f"/docs/pages/{page['id']}/history",
        "/docs/search?q=guide",
        f"/docs/pages/{page['id']}/comments",
        "/docs/comments",
        "/docs/proposals",
    ):
        separator = "&" if "?" in path else "?"
        response = await client.get(f"{path}{separator}offset={offset}", headers=ADMIN)
        assert response.status_code == 200, (path, response.text)
        assert response.json()["items"] == []
    overflow = await client.get(f"/docs/comments?offset={2**63}", headers=ADMIN)
    assert overflow.status_code == 422


@pytest.mark.parametrize(
    ("root_view", "reply_view"), [("draft", "published"), ("published", "draft")]
)
async def test_reply_rejects_explicit_audience_mismatch(
    client, users, root_view, reply_view
):
    """An explicit reply view cannot silently change its inherited audience."""
    page = await create(client)
    await publish(client, page)
    path = f"/docs/pages/{page['id']}/comments"
    root = await client.post(
        f"{path}?view={root_view}",
        headers=ADMIN,
        json={"revision_id": page["revision_id"], "body": "Root"},
    )
    assert root.status_code == 200
    body = {
        "revision_id": root.json()["revision_id"],
        "parent_id": root.json()["id"],
        "body": "Mismatched",
    }
    denied = await client.post(f"{path}?view={reply_view}", headers=ADMIN, json=body)
    assert denied.status_code == 409
    queue = (await client.get("/docs/comments", headers=ADMIN)).json()
    assert [item["body"] for item in queue["items"]] == ["Root"]
    matched = await client.post(
        f"{path}?view={root_view}", headers=ADMIN, json={**body, "body": "Matched"}
    )
    assert matched.status_code == 200 and matched.json()["public"] is (
        root_view == "published"
    )
    inherited = await client.post(
        path, headers=ADMIN, json={**body, "body": "Inherited"}
    )
    assert inherited.status_code == 200 and inherited.json()["public"] is (
        root_view == "published"
    )
