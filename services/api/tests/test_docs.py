"""Documentation audiences, immutable history, conflicts, anchors, proposals, and
CAS."""

import asyncio
import io
import json
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_live_changes import _heard

from ge_api.db.tables import User
from ge_api.db.tables.docs import DocRevision
from ge_api.services import docs
from ge_api.services.docs import PageIn
from ge_api.services.live_changes import readable_subjects
from ge_api.testing import as_user, statement_log
from ge_core.ports.identity import Principal, Role

ADMIN = as_user("dev-admin")
READER = as_user("dev-contributor")


@pytest.fixture(autouse=True)
def authenticated_requests_only(api_app, monkeypatch):
    """Disable the dev provider's anonymous fallback while exercising real auth
    checks."""
    identity = api_app.state.services.identity
    original = identity.authenticate

    async def explicit(headers):
        """Treat missing credentials as anonymous, preserving the provider for
        supplied ones."""
        if not any(key.lower() in {"authorization", "x-dev-user"} for key in headers):
            return None
        return await original(headers)

    monkeypatch.setattr(identity, "authenticate", explicit)


def block(text="Original instructions", key="intro"):
    """Use the actual BlockNote paragraph shape rather than a text-only fixture."""
    return {
        "id": key,
        "type": "paragraph",
        "props": {
            "textColor": "default",
            "backgroundColor": "default",
            "textAlignment": "left",
        },
        "content": [{"type": "text", "text": text, "styles": {}}],
        "children": [],
    }


async def create(client, slug="guide", **values):
    """Create a private operator draft and return its validated API representation."""
    response = await client.post(
        "/docs/pages",
        headers=ADMIN,
        json={
            "slug": slug,
            "title": "Guide",
            "blocks": [block()],
            "targets": [{"key": slug, "block_id": "intro"}],
            "source_refs": ["private/source.py"],
            **values,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def publish(client, page):
    """Publish exactly the draft revision returned by the API."""
    response = await client.post(
        f"/docs/pages/{page['id']}/publish",
        headers=ADMIN,
        json={"expected_revision_id": page["revision_id"]},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def edit(client, page, **values):
    """Save the complete current document using its expected revision guard."""
    body = {
        key: page[key]
        for key in (
            "slug",
            "title",
            "parent_id",
            "position",
            "blocks",
            "targets",
            "source_refs",
        )
    }
    response = await client.put(
        f"/docs/pages/{page['id']}",
        headers=ADMIN,
        json={**body, "expected_revision_id": page["revision_id"], **values},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_auth_and_draft_sources_are_never_public(client, users):
    """Readers see only published snapshots even after draft metadata and content
    change."""
    page = await create(client)
    assert (await client.get("/docs/pages")).status_code == 401
    assert (await client.get("/docs/pages/guide", headers=READER)).status_code == 404
    assert (
        await client.get("/docs/pages?view=draft", headers=READER)
    ).status_code == 403
    assert (
        await client.post(
            "/docs/pages", headers=READER, json={"slug": "bad", "title": "Bad"}
        )
    ).status_code == 403
    await publish(client, page)
    listed = (await client.get("/docs/pages", headers=READER)).json()["items"][0]
    assert "blocks" not in listed and "source_refs" not in listed
    changed = await edit(
        client,
        page,
        slug="secret-title",
        title="Private draft",
        blocks=[block("Secret instructions")],
    )
    visible = (await client.get("/docs/pages/guide", headers=READER)).json()
    assert visible["title"] == "Guide" and visible["revision_id"] == page["revision_id"]
    assert "source_refs" not in visible and "private/source.py" not in str(visible)
    assert (
        await client.get("/docs/pages/secret-title", headers=READER)
    ).status_code == 404
    assert (await client.get("/docs/search?q=Secret", headers=READER)).json()[
        "total"
    ] == 0
    assert (await client.get("/docs/search?q=Secret&view=draft", headers=ADMIN)).json()[
        "items"
    ][0]["revision_id"] == changed["revision_id"]


async def test_edit_publish_restore_conflicts_and_immutable_history(
    client, users, session
):
    """Stale saves and publishes fail; restore appends while the published pointer
    stays fixed."""
    first = await create(client)
    await publish(client, first)
    second = await edit(client, first, title="Changed title")
    stale = await client.post(
        f"/docs/pages/{first['id']}/publish",
        headers=ADMIN,
        json={"expected_revision_id": first["revision_id"]},
    )
    assert stale.status_code == 409
    stale = await client.put(
        f"/docs/pages/{first['id']}",
        headers=ADMIN,
        json={key: first[key] for key in ("slug", "title", "blocks")}
        | {"expected_revision_id": first["revision_id"]},
    )
    assert stale.status_code == 409
    restored = await client.post(
        f"/docs/pages/{first['id']}/restore",
        headers=ADMIN,
        json={
            "expected_revision_id": second["revision_id"],
            "revision_id": first["revision_id"],
        },
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["revision_id"] not in {
        first["revision_id"],
        second["revision_id"],
    }
    assert restored.json()["published_revision_id"] == first["revision_id"]
    history = await client.get(
        f"/docs/pages/{first['id']}/history?limit=2", headers=ADMIN
    )
    assert history.json()["total"] == 3 and len(history.json()["items"]) == 2
    assert (
        await client.get(f"/docs/pages/{first['id']}/history", headers=READER)
    ).status_code == 403
    with pytest.raises(sa.exc.DBAPIError, match="immutable"):
        async with session.begin_nested():
            await session.execute(
                sa.update(DocRevision)
                .where(DocRevision.id == UUID(first["revision_id"]))
                .values(title="mutated")
            )


async def test_hierarchy_and_slug_conflicts_are_transactional(client, users):
    """Draft and publication hierarchy reject cycles, duplicate slugs, and private
    parents."""
    parent = await create(client, "parent")
    child = await create(client, "child", parent_id=parent["id"])
    response = await client.post(
        f"/docs/pages/{child['id']}/publish",
        headers=ADMIN,
        json={"expected_revision_id": child["revision_id"]},
    )
    assert response.status_code == 409
    response = await client.put(
        f"/docs/pages/{parent['id']}",
        headers=ADMIN,
        json={
            "expected_revision_id": parent["revision_id"],
            "slug": "parent",
            "title": "Parent",
            "parent_id": child["id"],
        },
    )
    assert response.status_code == 409
    response = await client.post(
        "/docs/pages", headers=ADMIN, json={"slug": "parent", "title": "Duplicate"}
    )
    assert response.status_code == 409
    await publish(client, parent)
    await publish(client, child)
    assert (await client.get("/docs/pages", headers=READER)).json()["total"] == 2


async def test_comments_preserve_earlier_text_and_hide_private_threads(client, users):
    """Published discussions retain exact selected text while private threads stay
    private."""
    first = await create(client)
    await publish(client, first)
    response = await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=READER,
        json={
            "revision_id": first["revision_id"],
            "block_id": "intro",
            "quote": "Original",
            "start": 0,
            "end": 8,
            "body": "Please explain",
        },
    )
    assert response.status_code == 200, response.text
    comment = response.json()
    reply = await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=READER,
        json={
            "revision_id": first["revision_id"],
            "parent_id": comment["id"],
            "body": "A reply",
        },
    )
    assert reply.status_code == 200, reply.text
    changed = await edit(client, first, blocks=[block("Replacement instructions")])
    await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=ADMIN,
        json={"revision_id": changed["revision_id"], "body": "Private draft concern"},
    )
    public = (
        await client.get(f"/docs/pages/{first['id']}/comments", headers=READER)
    ).json()
    assert public["total"] == 2 and public["items"][0]["anchor_status"] == "current"
    await publish(client, changed)
    public = (
        await client.get(f"/docs/pages/{first['id']}/comments", headers=READER)
    ).json()
    original = next(c for c in public["items"] if c["id"] == comment["id"])
    assert (
        original["anchor_status"] == "earlier"
        and original["original_text"] == "Original instructions"
    )
    earlier_reply = await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=READER,
        json={
            "revision_id": first["revision_id"],
            "parent_id": comment["id"],
            "body": "Still discussing original",
        },
    )
    assert earlier_reply.status_code == 200, earlier_reply.text
    assert (
        await client.post(
            f"/docs/comments/{comment['id']}/resolve",
            headers=READER,
            json={"resolved": True},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/docs/comments/{comment['id']}/resolve",
            headers=ADMIN,
            json={"resolved": True},
        )
    ).status_code == 200
    unresolved = (
        await client.get("/docs/comments?resolved=false", headers=ADMIN)
    ).json()
    assert unresolved["total"] == 1


async def test_comment_anchor_tampering_is_refused(client, users):
    """Cross-page replies and fabricated text selections never become valid anchors."""
    page = await create(client)
    await publish(client, page)
    response = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=READER,
        json={
            "revision_id": page["revision_id"],
            "block_id": "intro",
            "quote": "wrong",
            "start": 0,
            "end": 5,
            "body": "Oops",
        },
    )
    assert response.status_code == 422
    response = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=READER,
        json={
            "revision_id": page["revision_id"],
            "block_id": "missing",
            "body": "Oops",
        },
    )
    assert response.status_code == 422


async def test_proposals_accept_once_into_draft_and_preserve_help_targets(
    client, users
):
    """Acceptance preserves the original contextual anchor and never publishes
    content."""
    page = await create(client)
    await publish(client, page)
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "kind": "replace",
            "target_block_id": "intro",
            "blocks": [block("Suggested instructions", "new-id")],
        },
    )
    assert response.status_code == 200, response.text
    proposal = response.json()
    assert (await client.get("/docs/proposals", headers=as_user("dev-lab"))).json()[
        "total"
    ] == 1
    accepted = await client.post(
        f"/docs/proposals/{proposal['id']}/accept",
        headers=ADMIN,
        json={"expected_revision_id": page["revision_id"]},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["blocks"][0]["id"] == "intro"
    assert accepted.json()["targets"][0]["block_id"] == "intro"
    assert accepted.json()["published_revision_id"] == page["revision_id"]
    assert (
        await client.post(
            f"/docs/proposals/{proposal['id']}/accept",
            headers=ADMIN,
            json={"expected_revision_id": accepted.json()["revision_id"]},
        )
    ).status_code == 409
    assert (await client.get("/docs/pages/guide", headers=READER)).json()["blocks"][0][
        "content"
    ][0]["text"] == "Original instructions"
    assert (await client.get("/docs/proposals", headers=READER)).json()["items"][0][
        "accepted_revision_id"
    ] is None


async def test_stale_insertion_proposals_do_not_overwrite(client, users):
    """A valid insertion needs review again after its immutable base becomes stale."""
    page = await create(client)
    await publish(client, page)
    body = {
        "page_id": page["id"],
        "base_revision_id": page["revision_id"],
        "kind": "insert",
        "target_block_id": "intro",
        "blocks": [block("Inserted", "fresh-id")],
    }
    response = await client.post("/docs/proposals", headers=READER, json=body)
    assert response.status_code == 200, response.text
    proposal = response.json()
    changed = await edit(client, page, title="Changed")
    assert (
        await client.post(
            f"/docs/proposals/{proposal['id']}/accept",
            headers=ADMIN,
            json={"expected_revision_id": changed["revision_id"]},
        )
    ).status_code == 409


async def test_new_page_proposal_is_private_after_acceptance(client, users):
    """Any vetted user can suggest a new page; acceptance creates only a private
    draft."""
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "kind": "new_page",
            "title": "New guide",
            "slug": "new-guide",
            "blocks": [block()],
        },
    )
    assert response.status_code == 200, response.text
    proposal = response.json()
    accepted = await client.post(
        f"/docs/proposals/{proposal['id']}/accept", headers=ADMIN, json={}
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["published_revision_id"] is None
    assert (
        await client.get("/docs/pages/new-guide", headers=READER)
    ).status_code == 404


async def test_seed_is_idempotent_and_private(client, users):
    """The explicit seed action creates seven private guides and never overwrites
    edits."""
    first = await client.post("/docs/seed", headers=ADMIN)
    assert first.status_code == 200, first.text
    assert len(first.json()["created"]) == 7
    second = await client.post("/docs/seed", headers=ADMIN)
    assert second.json() == {"created": [], "skipped": 7}
    assert (await client.get("/docs/pages", headers=READER)).json()["total"] == 0


async def test_authenticated_cas_images_require_a_public_reference(client, users):
    """Verified images remain private until referenced by a published snapshot."""
    content = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(content, "PNG")
    response = await client.post(
        "/docs/images",
        headers=ADMIN,
        files={"file": ("image.png", content.getvalue(), "image/png")},
    )
    assert response.status_code == 200, response.text
    uploaded = response.json()
    path = f"/docs/images/{uploaded['sha256']}"
    assert (await client.get(path)).status_code == 401
    assert (await client.get(path, headers=READER)).status_code == 404
    page = await create(
        client,
        blocks=[
            block(),
            {
                "id": "picture",
                "type": "image",
                "props": {"url": uploaded["url"], "caption": "Example"},
                "children": [],
            },
        ],
    )
    assert (await client.get(path, headers=ADMIN)).content == content.getvalue()
    await publish(client, page)
    assert (await client.get(path, headers=READER)).content == content.getvalue()
    assert (
        await client.post(
            "/docs/images",
            headers=ADMIN,
            files={"file": ("bad.png", b"<svg></svg>", "image/png")},
        )
    ).status_code == 422


async def test_live_subjects_and_list_bounds(session, client, users):
    """Only operators may subscribe to private changes and collection limits are
    enforced."""
    reader = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    admin = Principal(user_id="dev-admin", role=Role.ADMIN)
    assert await readable_subjects(session, reader, ["docs", "docs_drafts"]) == {"docs"}
    assert await readable_subjects(session, admin, ["docs", "docs_drafts"]) == {
        "docs",
        "docs_drafts",
    }
    dev = Principal(user_id="dev-dev", role=Role.DEV)
    assert await readable_subjects(session, dev, ["docs_drafts"]) == {"docs_drafts"}
    assert (
        await client.get("/docs/pages?limit=101", headers=READER)
    ).status_code == 422
    assert (await client.get("/docs/search?q=a", headers=READER)).status_code == 422


@pytest.mark.parametrize(
    "bad",
    [
        [{"id": "x", "type": "rawHtml", "content": "<script>"}],
        [block(), block()],
        [{"id": "x", "type": "image", "props": {"url": "https://external.test/track"}}],
        [
            {
                "id": "x",
                "type": "paragraph",
                "content": [
                    {"type": "link", "href": "javascript:alert(1)", "content": []}
                ],
            }
        ],
    ],
)
def test_blocknote_rejects_unsafe_or_ambiguous_content(bad):
    """Stored content has unique stable anchors and cannot embed unsafe destinations."""
    with pytest.raises(ValueError):
        PageIn(slug="guide", title="Guide", blocks=bad)


def test_real_blocknote_editor_fixture_round_trips():
    """Every configured editor block validates with actual BlockNote serialization."""
    fixture = (
        Path(__file__).parents[3]
        / "web/src/components/docs/docs-editor-blocknote.fixture.json"
    )
    blocks = json.loads(fixture.read_text())
    document = PageIn(
        slug="editor-fixture",
        title="Editor fixture",
        blocks=blocks,
        targets=[{"key": "whole-page", "block_id": None}],
    )
    assert document.blocks == blocks


async def test_concurrent_edits_and_accepts_have_exactly_one_winner(isolated_engine):
    """Real committed concurrent requests cannot lose an edit or apply a proposal
    twice."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    principal = Principal(user_id="docs-race", role=Role.ADMIN)
    async with factory() as seed:
        seed.add(User(user_id=principal.user_id, role=Role.ADMIN))
        await seed.commit()
        page = await docs.create_page(
            seed, principal, PageIn(slug="races", title="Races", blocks=[block()])
        )

    async def save(title):
        """Race an independent request against the same expected draft revision."""
        async with factory() as writer:
            try:
                return await docs.edit_page(
                    writer,
                    principal,
                    page["id"],
                    docs.PageEdit(
                        slug="races",
                        title=title,
                        blocks=[block()],
                        expected_revision_id=page["revision_id"],
                    ),
                )
            except HTTPException as exc:
                return exc.status_code

    edits = await asyncio.gather(save("First writer"), save("Second writer"))
    assert sum(isinstance(result, dict) for result in edits) == 1
    assert 409 in edits
    winner = next(result for result in edits if isinstance(result, dict))
    async with factory() as writer:
        proposal = await docs.add_proposal(
            writer,
            principal,
            docs.ProposalIn(
                page_id=page["id"],
                base_revision_id=winner["revision_id"],
                kind="insert",
                target_block_id="intro",
                blocks=[block("Inserted", "new-block")],
            ),
        )

    async def accept():
        """Race two operator decisions against the same pending proposal."""
        async with factory() as writer:
            try:
                return await docs.accept_proposal(
                    writer,
                    principal,
                    proposal["id"],
                    docs.AcceptIn(expected_revision_id=winner["revision_id"]),
                )
            except HTTPException as exc:
                return exc.status_code

    accepted = await asyncio.gather(accept(), accept())
    assert sum(isinstance(result, dict) for result in accepted) == 1
    assert 409 in accepted
    async with factory() as check:
        count = await check.scalar(
            sa.select(sa.func.count())
            .select_from(DocRevision)
            .where(DocRevision.page_id == page["id"])
        )
    assert count == 3


async def test_committed_doc_notifications_respect_publication_audience(
    isolated_engine,
):
    """Draft-only commits wake operators; publication and public feedback also wake
    readers."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    principal = Principal(user_id="docs-events", role=Role.ADMIN)
    async with factory() as seed:
        seed.add(User(user_id=principal.user_id, role=Role.ADMIN))
        await seed.commit()
    async with _heard(isolated_engine) as heard:
        async with factory() as writer:
            page = await docs.create_page(
                writer,
                principal,
                PageIn(slug="events", title="Events", blocks=[block()]),
            )
        assert await asyncio.wait_for(heard.get(), 5) == "docs_drafts"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), 0.1)
        async with factory() as writer:
            await docs.add_comment(
                writer,
                principal,
                page["id"],
                docs.CommentIn(
                    revision_id=page["revision_id"], body="Private draft discussion"
                ),
            )
        assert await asyncio.wait_for(heard.get(), 5) == "docs_drafts"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), 0.1)
        async with factory() as writer:
            await docs.publish_page(
                writer,
                principal,
                page["id"],
                docs.Expected(expected_revision_id=page["revision_id"]),
            )
        assert {await asyncio.wait_for(heard.get(), 5) for _ in range(2)} == {
            "docs",
            "docs_drafts",
        }
        async with factory() as writer:
            await docs.add_comment(
                writer,
                principal,
                page["id"],
                docs.CommentIn(
                    revision_id=page["revision_id"], body="Published discussion"
                ),
            )
        assert {await asyncio.wait_for(heard.get(), 5) for _ in range(2)} == {
            "docs",
            "docs_drafts",
        }


async def test_rejection_explanation_is_preserved_for_readers(client, users):
    """A rejected public suggestion retains its operator's bounded explanation."""
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={"kind": "new_page", "title": "Idea", "slug": "idea", "blocks": [block()]},
    )
    proposal = response.json()
    response = await client.post(
        f"/docs/proposals/{proposal['id']}/reject",
        headers=ADMIN,
        json={"reason": "Covered by the existing guide."},
    )
    assert response.status_code == 200, response.text
    assert response.json()["decision_note"] == "Covered by the existing guide."
    visible = (await client.get("/docs/proposals", headers=READER)).json()["items"][0]
    assert visible["decision_note"] == "Covered by the existing guide."


async def test_published_slug_alias_resolves_current_snapshot_without_draft_leak(
    client, users
):
    """Old published links follow a rename while private renames stay unreadable."""
    first = await create(client, "original-link")
    await publish(client, first)
    renamed = await edit(
        client, first, slug="renamed-link", title="Current public title"
    )
    await publish(client, renamed)
    await edit(client, renamed, slug="private-link", title="Secret unpublished title")
    old_link = await client.get("/docs/pages/original-link", headers=READER)
    assert old_link.status_code == 200, old_link.text
    assert old_link.json()["slug"] == "renamed-link"
    assert old_link.json()["title"] == "Current public title"
    assert old_link.json()["revision_id"] == renamed["revision_id"]
    assert "source_refs" not in old_link.json()
    assert (
        await client.get("/docs/pages/private-link", headers=READER)
    ).status_code == 404
    collision = await client.post(
        "/docs/pages",
        headers=ADMIN,
        json={"slug": "original-link", "title": "Different page"},
    )
    assert collision.status_code == 409
    by_id = await client.get(f"/docs/pages/by-id/{first['id']}", headers=READER)
    assert by_id.json()["slug"] == "renamed-link"


@pytest.mark.parametrize("operation", ["create", "edit", "proposal"])
async def test_creation_route_slug_is_reserved_at_every_admission(
    client, users, operation
):
    """The creation route cannot become a page slug through edits or suggestions."""
    body = {"slug": "new", "title": "A real title", "blocks": [block()]}
    if operation == "edit":
        page = await create(client)
        response = await client.put(
            f"/docs/pages/{page['id']}",
            headers=ADMIN,
            json=body | {"expected_revision_id": page["revision_id"]},
        )
    else:
        path = "/docs/proposals" if operation == "proposal" else "/docs/pages"
        response = await client.post(
            path,
            headers=READER if operation == "proposal" else ADMIN,
            json=body | ({"kind": "new_page"} if operation == "proposal" else {}),
        )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("title", ["   ", "\t\n"])
async def test_blank_new_page_proposal_titles_are_rejected_on_submission(
    client, users, title
):
    """Reject blank titles before a proposal can reach operator acceptance."""
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "kind": "new_page",
            "slug": "valid-proposal",
            "title": title,
            "blocks": [block()],
        },
    )
    assert response.status_code == 422, response.text
    assert (await client.get("/docs/proposals", headers=READER)).json()["total"] == 0


@pytest.mark.parametrize(
    ("kind", "replacement"),
    [
        ("insert", [block("Duplicate target", "intro")]),
        (
            "replace",
            [block("New first block", "replacement"), block("Collision", "elsewhere")],
        ),
        (
            "replace",
            [block("Rewritten first ID", "replacement"), block("Collision", "intro")],
        ),
    ],
    ids=["insert-existing-target", "replace-existing-sibling", "rewritten-target"],
)
async def test_proposal_admission_rejects_conflicts_in_combined_base(
    client, users, kind, replacement
):
    """Reject transformed block conflicts before storing an invalid suggestion."""
    page = await create(client, blocks=[block(), block("Keep this", "elsewhere")])
    await publish(client, page)
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "kind": kind,
            "target_block_id": "intro",
            "blocks": replacement,
        },
    )
    assert response.status_code == 422, response.text
    assert (await client.get("/docs/proposals", headers=READER)).json()["total"] == 0


@pytest.mark.parametrize("reuse_removed_child", [False, True])
async def test_proposal_admission_preserves_valid_replacement_ids(
    client, users, reuse_removed_child
):
    """Allow the target ID and IDs freed when the replaced subtree is removed."""
    original = block() | {"children": [block("Old nested section", "nested")]}
    page = await create(client, blocks=[original, block("Keep this", "elsewhere")])
    await publish(client, page)
    replacement = [block("Updated instructions", "intro")]
    if reuse_removed_child:
        replacement = [
            block("First ID is rewritten", "replacement"),
            block("Promoted nested section", "nested"),
        ]
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "kind": "replace",
            "target_block_id": "intro",
            "blocks": replacement,
        },
    )
    assert response.status_code == 200, response.text
    accepted = await client.post(
        f"/docs/proposals/{response.json()['id']}/accept",
        headers=ADMIN,
        json={"expected_revision_id": page["revision_id"]},
    )
    assert accepted.status_code == 200, accepted.text
    expected_ids = (
        ["intro", "nested", "elsewhere"]
        if reuse_removed_child
        else ["intro", "elsewhere"]
    )
    assert [item["id"] for item in accepted.json()["blocks"]] == expected_ids


@pytest.mark.parametrize("retain_targeted_child", [False, True])
async def test_proposal_admission_preserves_existing_child_targets(
    client, users, retain_targeted_child
):
    """A replacement must retain every block referenced by the base page's links."""
    child = block("Linked child section", "linked-child")
    page = await create(
        client,
        blocks=[block() | {"children": [child]}],
        targets=[
            {"key": "guide", "block_id": "intro"},
            {"key": "linked-section", "block_id": "linked-child"},
        ],
    )
    await publish(client, page)
    replacement = block("Proposed replacement", "replacement")
    if retain_targeted_child:
        replacement["children"] = [child]
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "kind": "replace",
            "target_block_id": "intro",
            "blocks": [replacement],
        },
    )
    if not retain_targeted_child:
        assert response.status_code == 422, response.text
        assert (await client.get("/docs/proposals", headers=READER)).json()[
            "total"
        ] == 0
        return
    assert response.status_code == 200, response.text
    accepted = await client.post(
        f"/docs/proposals/{response.json()['id']}/accept",
        headers=ADMIN,
        json={"expected_revision_id": page["revision_id"]},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["targets"] == page["targets"]
    assert accepted.json()["blocks"][0]["children"][0]["id"] == "linked-child"


def image_block(sha="a" * 64):
    """Reference documentation image metadata through the real authenticated route."""
    return {
        "id": "proposed-image",
        "type": "image",
        "props": {"url": f"/api/ge/docs/images/{sha}"},
        "children": [],
    }


@pytest.mark.parametrize("kind", ["insert", "new_page"])
@pytest.mark.parametrize("uploaded", [False, True])
async def test_proposal_images_require_existing_metadata(client, users, kind, uploaded):
    """Image proposals need uploaded CAS metadata before they enter the review queue."""
    sha = "a" * 64
    if uploaded:
        content = io.BytesIO()
        Image.new("RGB", (2, 2), "blue").save(content, "PNG")
        image = await client.post(
            "/docs/images",
            headers=ADMIN,
            files={"file": ("proposal.png", content.getvalue(), "image/png")},
        )
        assert image.status_code == 200, image.text
        sha = image.json()["sha256"]
    body = {"kind": kind, "blocks": [image_block(sha)]}
    if kind == "insert":
        page = await create(client)
        await publish(client, page)
        body.update(
            page_id=page["id"],
            base_revision_id=page["revision_id"],
            target_block_id="intro",
        )
    else:
        body.update(title="Proposed illustrated guide", slug="illustrated-guide")
    response = await client.post("/docs/proposals", headers=READER, json=body)
    assert response.status_code == (200 if uploaded else 422), response.text
    queued = (await client.get("/docs/proposals", headers=READER)).json()
    assert queued["total"] == (1 if uploaded else 0)
    if uploaded:
        expected = (
            {"expected_revision_id": page["revision_id"]} if kind == "insert" else {}
        )
        accepted = await client.post(
            f"/docs/proposals/{response.json()['id']}/accept",
            headers=ADMIN,
            json=expected,
        )
        assert accepted.status_code == 200, accepted.text


def animation_bytes(format, frames):
    """Encode distinct real animation frames without a decoder or metadata mock."""
    images = [
        Image.new("RGB", (2, 2), (i % 256, i * 47 % 256, i * 91 % 256))
        for i in range(frames)
    ]
    output = io.BytesIO()
    images[0].save(
        output,
        format,
        save_all=True,
        append_images=images[1:],
        duration=20,
        loop=0,
        lossless=True,
    )
    return output.getvalue()


@pytest.mark.parametrize("format", ["GIF", "WEBP"])
@pytest.mark.parametrize("budget", ["frames", "decoded_pixels"])
async def test_animated_image_uploads_bound_all_decoded_frames(
    client, users, monkeypatch, format, budget
):
    """Reject small files whose aggregate animation work exceeds the decoded budget."""
    from ge_api.routers import docs as docs_router

    if budget == "decoded_pixels":
        monkeypatch.setattr(docs_router, "MAX_IMAGE_DECODED_PIXELS", 12, raising=False)
    data = animation_bytes(format, 101 if budget == "frames" else 4)
    assert len(data) < 8 * 1024 * 1024
    with Image.open(io.BytesIO(data)) as image:
        assert image.n_frames == (101 if budget == "frames" else 4)
    response = await client.post(
        "/docs/images",
        headers=ADMIN,
        files={
            "file": (f"animation.{format.lower()}", data, f"image/{format.lower()}")
        },
    )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("format", ["GIF", "WEBP"])
async def test_small_animated_image_uploads_remain_supported(client, users, format):
    """Valid short animations remain supported alongside static documentation images."""
    data = animation_bytes(format, 3)
    response = await client.post(
        "/docs/images",
        headers=ADMIN,
        files={
            "file": (f"animation.{format.lower()}", data, f"image/{format.lower()}")
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["content_type"] == f"image/{format.lower()}"
    stored = await client.get(
        f"/docs/images/{response.json()['sha256']}", headers=ADMIN
    )
    assert stored.content == data


async def test_seed_recognizes_renamed_published_guides(client, users):
    """Renaming a published seed guide cannot make a later import recreate it."""
    initial = await client.post("/docs/seed", headers=ADMIN)
    assert initial.status_code == 200, initial.text
    original = initial.json()["created"][0]
    await publish(client, original)
    renamed = await edit(
        client, original, slug="renamed-seed-guide", title="Operator-authored title"
    )
    await publish(client, renamed)
    repeated = await client.post("/docs/seed", headers=ADMIN)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json() == {"created": [], "skipped": 7}
    current = await client.get(
        f"/docs/pages/by-id/{original['id']}?view=draft", headers=ADMIN
    )
    assert current.json()["revision_id"] == renamed["revision_id"]
    assert current.json()["title"] == "Operator-authored title"


async def test_seed_alias_retains_parent_identity_for_new_guides(
    client, users, monkeypatch
):
    """New seed children resolve their renamed parent's historical published slug."""
    from ge_api.routers import docs as docs_router

    source = [{"slug": "seed-parent", "title": "Parent guide", "blocks": [block()]}]
    seed_path = Path(docs_router.__file__).parents[1] / "docs_seed.json"
    original_read = Path.read_text

    def seed_source(path, *args, **kwargs):
        """Read evolving seed content only from the configured source path."""
        return (
            json.dumps(source)
            if path == seed_path
            else original_read(path, *args, **kwargs)
        )

    monkeypatch.setattr(Path, "read_text", seed_source)
    first = await client.post("/docs/seed", headers=ADMIN)
    assert first.status_code == 200, first.text
    parent = first.json()["created"][0]
    await publish(client, parent)
    renamed = await edit(client, parent, slug="renamed-parent")
    await publish(client, renamed)
    source.append(
        {
            "slug": "seed-child",
            "title": "Child guide",
            "parent_slug": "seed-parent",
            "blocks": [block()],
        }
    )
    repeated = await client.post("/docs/seed", headers=ADMIN)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["skipped"] == 1
    assert len(repeated.json()["created"]) == 1
    assert repeated.json()["created"][0]["parent_id"] == parent["id"]


async def test_private_draft_threads_stay_private_after_publication(client, users):
    """Publishing content cannot publish private thread text or inherited replies."""
    page = await create(client)
    root = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=ADMIN,
        json={"revision_id": page["revision_id"], "body": "Private operator concern"},
    )
    assert root.status_code == 200, root.text
    thread = root.json()
    await publish(client, page)
    visible = await client.get(f"/docs/pages/{page['id']}/comments", headers=READER)
    assert visible.json()["items"] == []
    denied = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=READER,
        json={
            "revision_id": page["revision_id"],
            "parent_id": thread["id"],
            "body": "Guessing a private thread ID",
        },
    )
    assert denied.status_code == 404, denied.text
    private_reply = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=ADMIN,
        json={
            "revision_id": page["revision_id"],
            "parent_id": thread["id"],
            "body": "Private reply after publication",
        },
    )
    assert private_reply.status_code == 200, private_reply.text
    assert (
        await client.get(f"/docs/pages/{page['id']}/comments", headers=READER)
    ).json()["items"] == []
    assert (await client.get("/docs/comments", headers=ADMIN)).json()["total"] == 2
    public_root = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=READER,
        json={"revision_id": page["revision_id"], "body": "Public reader question"},
    )
    assert public_root.status_code == 200, public_root.text
    public_reply = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=ADMIN,
        json={
            "revision_id": page["revision_id"],
            "parent_id": public_root.json()["id"],
            "body": "Public operator response",
        },
    )
    assert public_reply.status_code == 200, public_reply.text
    visible = (
        await client.get(f"/docs/pages/{page['id']}/comments", headers=READER)
    ).json()
    assert {item["body"] for item in visible["items"]} == {
        "Public reader question",
        "Public operator response",
    }


async def test_private_thread_decisions_only_notify_operators_after_publish(
    isolated_engine,
):
    """A formerly draft thread keeps its private notification audience after publish."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    principal = Principal(user_id="docs-private-events", role=Role.ADMIN)
    async with factory() as writer:
        writer.add(User(user_id=principal.user_id, role=Role.ADMIN))
        await writer.commit()
        page = await docs.create_page(
            writer,
            principal,
            PageIn(slug="private-events", title="Private events", blocks=[block()]),
        )
        comment = await docs.add_comment(
            writer,
            principal,
            page["id"],
            docs.CommentIn(
                revision_id=page["revision_id"], body="Private before publish"
            ),
        )
        await docs.publish_page(
            writer,
            principal,
            page["id"],
            docs.Expected(expected_revision_id=page["revision_id"]),
        )
    async with _heard(isolated_engine) as heard:
        async with factory() as writer:
            await docs.resolve_comment(
                writer, principal, comment["id"], docs.ResolveIn(resolved=True)
            )
        assert await asyncio.wait_for(heard.get(), 5) == "docs_drafts"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), 0.1)
        async with factory() as writer:
            await docs.add_comment(
                writer,
                principal,
                page["id"],
                docs.CommentIn(
                    revision_id=page["revision_id"],
                    parent_id=comment["id"],
                    body="Private after publish",
                ),
            )
        assert await asyncio.wait_for(heard.get(), 5) == "docs_drafts"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), 0.1)


async def test_reply_parent_lookup_uses_identity_map(client, users, session):
    """Two parent get calls reuse one loaded instance and issue only one SELECT."""
    page = await create(client)
    await publish(client, page)
    comment = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=READER,
        json={"revision_id": page["revision_id"], "body": "A public thread"},
    )
    assert comment.status_code == 200, comment.text
    session.expunge_all()
    with statement_log(session) as statements:
        response = await client.post(
            f"/docs/pages/{page['id']}/comments",
            headers=READER,
            json={
                "revision_id": page["revision_id"],
                "parent_id": comment.json()["id"],
                "body": "Public reply",
            },
        )
    assert response.status_code == 200, response.text
    parent_reads = [sql for sql in statements if "FROM doc_comments" in sql]
    assert len(parent_reads) == 1, parent_reads


async def test_document_image_metadata_validation_uses_one_query(
    client, users, session
):
    """Distinct uploaded image references are checked by one bounded metadata query."""
    blocks = []
    for index, color in enumerate(("red", "green", "blue")):
        data = io.BytesIO()
        Image.new("RGB", (2, 2), color).save(data, "PNG")
        response = await client.post(
            "/docs/images",
            headers=ADMIN,
            files={"file": ("image.png", data.getvalue(), "image/png")},
        )
        assert response.status_code == 200, response.text
        blocks.append(image_block(response.json()["sha256"]) | {"id": f"image-{index}"})
    with statement_log(session) as statements:
        await docs.validate_images(session, blocks)
    metadata_reads = [sql for sql in statements if "FROM doc_images" in sql]
    assert len(metadata_reads) == 1, metadata_reads


def test_comment_audience_migration_preserves_legacy_threads(database_url):
    """Backfill root audiences and retain inherited privacy without losing comments."""
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from alembic import command
    from test_migrations import _alembic_config

    from ge_api.db.tables.docs import DocComment, DocPage, DocPublication
    from ge_api.testing import temporary_migrated_database

    with temporary_migrated_database(
        database_url, purpose="docs-comment-audience"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, "8a63de71c502")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            page_id, revision_id, draft_id = uuid4(), uuid4(), uuid4()
            (
                private_id,
                public_id,
                private_reply_id,
                public_reply_id,
                draft_comment_id,
            ) = [uuid4() for _ in range(5)]
            published_at = datetime(2026, 11, 5, 12, tzinfo=UTC)
            before, after = (
                published_at - timedelta(hours=1),
                published_at + timedelta(hours=1),
            )
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(User).values(user_id="legacy-docs", role=Role.ADMIN)
                )
                connection.execute(sa.insert(DocPage).values(id=page_id))
                for rev in (revision_id, draft_id):
                    connection.execute(
                        sa.insert(DocRevision).values(
                            id=rev,
                            page_id=page_id,
                            slug="legacy-guide",
                            title="Legacy guide",
                            position=0,
                            blocks="[]",
                            targets="[]",
                            source_refs="[]",
                            search_text="Legacy guide",
                            created_by="legacy-docs",
                        )
                    )
                connection.execute(
                    sa.insert(DocPublication).values(
                        revision_id=revision_id,
                        created_by="legacy-docs",
                        created_at=published_at,
                    )
                )
                connection.execute(
                    sa.update(DocPage)
                    .where(DocPage.id == page_id)
                    .values(revision_id=draft_id, published_revision_id=revision_id)
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO doc_comments (id, page_id, revision_id, body, "
                        "parent_id, resolved, author_id, created_at) "
                        "VALUES (:id, :page, :revision, :body, :parent, false, "
                        "'legacy-docs', :created)"
                    ),
                    [
                        {
                            "id": private_id,
                            "page": page_id,
                            "revision": revision_id,
                            "body": "Private root",
                            "parent": None,
                            "created": before,
                        },
                        {
                            "id": public_id,
                            "page": page_id,
                            "revision": revision_id,
                            "body": "Public root",
                            "parent": None,
                            "created": after,
                        },
                        {
                            "id": private_reply_id,
                            "page": page_id,
                            "revision": revision_id,
                            "body": "Private later reply",
                            "parent": private_id,
                            "created": after,
                        },
                        {
                            "id": public_reply_id,
                            "page": page_id,
                            "revision": revision_id,
                            "body": "Public later reply",
                            "parent": public_id,
                            "created": after,
                        },
                        {
                            "id": draft_comment_id,
                            "page": page_id,
                            "revision": draft_id,
                            "body": "Unpublished root",
                            "parent": None,
                            "created": after,
                        },
                    ],
                )
            command.upgrade(config, "head")
            with engine.connect() as connection:
                audiences = dict(
                    connection.execute(
                        sa.select(DocComment.id, DocComment.public)
                    ).all()
                )
            assert audiences == {
                private_id: False,
                public_id: True,
                private_reply_id: False,
                public_reply_id: True,
                draft_comment_id: False,
            }
            with (
                pytest.raises(sa.exc.DBAPIError, match="audience is immutable"),
                engine.begin() as connection,
            ):
                connection.execute(
                    sa.update(DocComment)
                    .where(DocComment.id == private_id)
                    .values(public=True)
                )
        finally:
            engine.dispose()
