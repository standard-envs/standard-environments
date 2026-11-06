"""Documentation discussion API and committed audience events."""

import asyncio
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_docs_pages import (
    ADMIN,
    READER,
    block,
    create,
    edit,
    publish,
)
from test_docs_pages import authenticated_requests_only as authenticated_requests_only
from test_live_changes import _heard

from ge_api.db.tables import User
from ge_api.db.tables.docs import DocComment
from ge_api.services import docs_comments as docs
from ge_api.services import docs_pages as pages
from ge_api.services.docs_content import CommentIn, Expected, PageIn, ResolveIn
from ge_api.testing import statement_log
from ge_core.ports.identity import Principal, Role


async def test_resolve_response_uses_the_threads_visible_revision(client, users):
    """Public decisions compare with published text while private ones use drafts."""
    page = await create(client)
    await publish(client, page)
    public = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=READER,
        json={
            "revision_id": page["revision_id"],
            "block_id": "intro",
            "body": "Public",
        },
    )
    assert public.status_code == 200, public.text
    draft = await edit(client, page, blocks=[block("Private changed text")])
    private = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=ADMIN,
        json={
            "revision_id": draft["revision_id"],
            "block_id": "intro",
            "body": "Private",
        },
    )
    assert private.status_code == 200, private.text
    for root in (public.json(), private.json()):
        response = await client.post(
            f"/docs/comments/{root['id']}/resolve",
            headers=ADMIN,
            json={"resolved": True},
        )
        assert response.status_code == 200, response.text
        assert response.json()["anchor_status"] == "current"
    await publish(client, draft)
    response = await client.post(
        f"/docs/comments/{public.json()['id']}/resolve",
        headers=ADMIN,
        json={"resolved": False},
    )
    assert response.status_code == 200, response.text
    assert response.json()["anchor_status"] == "earlier"


@pytest.mark.parametrize(
    "text",
    ["a" * 240_000, '\\\n"\t' * 20_000, "🙂" * 50_000],
    ids=["ascii", "escaped", "unicode"],
)
async def test_comment_pages_bound_repeated_anchor_content(
    client, users, session, text
):
    """Large anchors page by bytes without dropping items or exposing private ones."""
    page = await create(client, blocks=[block(text)])
    await publish(client, page)
    session.add_all(
        [
            DocComment(
                page_id=UUID(page["id"]),
                revision_id=UUID(page["revision_id"]),
                block_id="intro",
                original_text=text,
                body=f"Comment {index}",
                public=True,
                author_id="dev-contributor",
            )
            for index in range(100)
        ]
    )
    await session.commit()
    response = await client.get(
        f"/docs/pages/{page['id']}/comments?limit=100", headers=READER
    )
    assert response.status_code == 200, response.text
    assert len(response.content) <= 2 * 1024 * 1024
    first = response.json()
    assert first["total"] == 100 and 0 < len(first["items"]) < 100
    following = await client.get(
        f"/docs/pages/{page['id']}/comments?limit=100&offset={len(first['items'])}",
        headers=READER,
    )
    assert following.status_code == 200, following.text
    assert first["items"][-1]["id"] != following.json()["items"][0]["id"]
    assert all(item["original_text"] == text for item in first["items"])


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
    operator_reply = await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=ADMIN,
        json={
            "revision_id": first["revision_id"],
            "parent_id": comment["id"],
            "body": "Public operator reply",
        },
    )
    assert operator_reply.status_code == 200, operator_reply.text
    assert operator_reply.json()["anchor_status"] == "current"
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
    assert earlier_reply.json()["anchor_status"] == "earlier"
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


@pytest.mark.parametrize(
    ("original", "changed", "start", "status"),
    [
        ("alpha beta", "alpha  beta", 6, "earlier"),
        ("alpha  beta", "alpha beta", 7, "earlier"),
        ("alpha beta", "alpha beta  ", 6, "current"),
    ],
)
async def test_whitespace_edits_preserve_only_valid_selection_offsets(
    client, users, original, changed, start, status
):
    """Whitespace changes cannot make a stale quote offset appear current."""
    page = await create(client, blocks=[block(original)])
    await publish(client, page)
    selected = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=READER,
        json={
            "revision_id": page["revision_id"],
            "block_id": "intro",
            "quote": "beta",
            "start": start,
            "end": start + 4,
            "body": "Selected",
        },
    )
    assert selected.status_code == 200, selected.text
    block_comment = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=READER,
        json={
            "revision_id": page["revision_id"],
            "block_id": "intro",
            "body": "Whole block",
        },
    )
    assert block_comment.status_code == 200, block_comment.text
    updated = await edit(client, page, blocks=[block(changed)])
    await publish(client, updated)
    response = await client.get(f"/docs/pages/{page['id']}/comments", headers=READER)
    by_body = {item["body"]: item for item in response.json()["items"]}
    assert by_body["Selected"]["anchor_status"] == status
    assert by_body["Selected"]["original_text"] == original
    assert by_body["Selected"]["start"] == start
    assert by_body["Whole block"]["anchor_status"] == "current"


async def test_queue_uses_each_pages_own_current_revision(client, users):
    """An operator queue compares each thread with its own page's draft."""
    first = await create(client, slug="first", blocks=[block("First text")])
    second = await create(client, slug="second", blocks=[block("Second text")])
    for page in (first, second):
        response = await client.post(
            f"/docs/pages/{page['id']}/comments",
            headers=ADMIN,
            json={
                "revision_id": page["revision_id"],
                "block_id": "intro",
                "body": page["slug"],
            },
        )
        assert response.status_code == 200, response.text
    await edit(client, first, blocks=[block("Changed first text")])
    result = await client.get("/docs/comments", headers=ADMIN)
    assert result.status_code == 200, result.text
    status = {item["body"]: item["anchor_status"] for item in result.json()["items"]}
    assert status == {"first": "earlier", "second": "current"}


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
            page = await pages.create_page(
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
                CommentIn(
                    revision_id=page["revision_id"], body="Private draft discussion"
                ),
            )
        assert await asyncio.wait_for(heard.get(), 5) == "docs_drafts"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), 0.1)
        async with factory() as writer:
            await pages.publish_page(
                writer,
                principal,
                page["id"],
                Expected(expected_revision_id=page["revision_id"]),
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
                CommentIn(revision_id=page["revision_id"], body="Published discussion"),
            )
        assert {await asyncio.wait_for(heard.get(), 5) for _ in range(2)} == {
            "docs",
            "docs_drafts",
        }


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
        page = await pages.create_page(
            writer,
            principal,
            PageIn(slug="private-events", title="Private events", blocks=[block()]),
        )
        comment = await docs.add_comment(
            writer,
            principal,
            page["id"],
            CommentIn(revision_id=page["revision_id"], body="Private before publish"),
        )
        await pages.publish_page(
            writer,
            principal,
            page["id"],
            Expected(expected_revision_id=page["revision_id"]),
        )
    async with _heard(isolated_engine) as heard:
        async with factory() as writer:
            await docs.resolve_comment(
                writer, principal, comment["id"], ResolveIn(resolved=True)
            )
        assert await asyncio.wait_for(heard.get(), 5) == "docs_drafts"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), 0.1)
        async with factory() as writer:
            await docs.add_comment(
                writer,
                principal,
                page["id"],
                CommentIn(
                    revision_id=page["revision_id"],
                    parent_id=comment["id"],
                    body="Private after publish",
                ),
            )
        assert await asyncio.wait_for(heard.get(), 5) == "docs_drafts"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), 0.1)


async def test_reply_parent_read_stays_within_sql_budget(client, users, session):
    """Reply parent admission issues only one parent SELECT."""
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


async def test_reply_boundaries_and_private_queue_authorization(client, users):
    """Reject stale roots, nested or cross-page replies and private queue reads."""
    first = await create(client, slug="first")
    second = await create(client, slug="second")
    await publish(client, first)
    await publish(client, second)
    root = await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=READER,
        json={"revision_id": first["revision_id"], "body": "Root"},
    )
    assert root.status_code == 200, root.text
    reply = await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=READER,
        json={
            "revision_id": first["revision_id"],
            "parent_id": root.json()["id"],
            "body": "Reply",
        },
    )
    assert reply.status_code == 200, reply.text
    nested = await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=READER,
        json={
            "revision_id": first["revision_id"],
            "parent_id": reply.json()["id"],
            "body": "Nested",
        },
    )
    assert nested.status_code == 422
    crossed = await client.post(
        f"/docs/pages/{second['id']}/comments",
        headers=READER,
        json={
            "revision_id": second["revision_id"],
            "parent_id": root.json()["id"],
            "body": "Cross-page",
        },
    )
    assert crossed.status_code == 422
    updated = await edit(client, first, blocks=[block("Updated text")])
    await publish(client, updated)
    stale = await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=READER,
        json={"revision_id": first["revision_id"], "body": "Stale root"},
    )
    assert stale.status_code == 409
    mismatched = await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=READER,
        json={
            "revision_id": updated["revision_id"],
            "parent_id": root.json()["id"],
            "body": "Wrong revision",
        },
    )
    assert mismatched.status_code == 409
    old_reply = await client.post(
        f"/docs/pages/{first['id']}/comments",
        headers=READER,
        json={
            "revision_id": first["revision_id"],
            "parent_id": root.json()["id"],
            "body": "Original thread",
        },
    )
    assert old_reply.status_code == 200, old_reply.text
    for path in ("/docs/comments", f"/docs/pages/{first['id']}/comments?view=draft"):
        assert (await client.get(path, headers=READER)).status_code == 403
    visible = await client.get(f"/docs/pages/{first['id']}/comments", headers=READER)
    assert {item["body"] for item in visible.json()["items"]} == {
        "Root",
        "Reply",
        "Original thread",
    }


async def test_image_anchor_tracks_image_replacements(client, users):
    """A replacement image is earlier even when its caption has not changed."""
    import io

    from PIL import Image

    urls = []
    for color in ("red", "blue"):
        image = io.BytesIO()
        Image.new("RGB", (2, 2), color).save(image, format="PNG")
        upload = await client.post(
            "/docs/images",
            headers=ADMIN,
            files={"file": ("image.png", image.getvalue(), "image/png")},
        )
        assert upload.status_code == 200, upload.text
        urls.append(upload.json()["url"])

    def image_block(url):
        """Keep the block identity and caption while changing its image."""
        return {
            "id": "image",
            "type": "image",
            "props": {"url": url, "caption": ""},
            "children": [],
        }

    page = await create(client, blocks=[block(), image_block(urls[0])])
    await publish(client, page)
    response = await client.post(
        f"/docs/pages/{page['id']}/comments",
        headers=READER,
        json={
            "revision_id": page["revision_id"],
            "block_id": "image",
            "body": "Image comment",
        },
    )
    assert response.status_code == 200, response.text
    same = await edit(client, page, title="Same image")
    await publish(client, same)
    response = await client.get(f"/docs/pages/{page['id']}/comments", headers=READER)
    assert response.json()["items"][0]["anchor_status"] == "current"
    replacement = await edit(client, same, blocks=[block(), image_block(urls[1])])
    await publish(client, replacement)
    response = await client.get(f"/docs/pages/{page['id']}/comments", headers=READER)
    assert response.json()["items"][0]["anchor_status"] == "earlier"
