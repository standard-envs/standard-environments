"""Documentation page and asset API contracts."""

import io
from uuid import UUID

import pytest
import sqlalchemy as sa
from PIL import Image

from ge_api.db.tables.docs import DocRevision
from ge_api.services import docs_pages as docs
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


def image_block(sha="a" * 64):
    """Reference documentation image metadata through the real authenticated route."""
    return {
        "id": "proposed-image",
        "type": "image",
        "props": {"url": f"/api/ge/docs/images/{sha}"},
        "children": [],
    }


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


@pytest.mark.parametrize("declared", [None, "1", "999999999"])
async def test_image_upload_bounds_stream_before_multipart_parsing(
    client, users, declared
):
    """An absent or dishonest length cannot force the complete upload to spool."""
    consumed = 0
    boundary = "docs-upload-boundary"

    async def chunks():
        """Stream a valid multipart body with an oversized image part."""
        nonlocal consumed
        yield (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            'filename="image.png"\r\nContent-Type: image/png\r\n\r\n'
        ).encode()
        for _ in range(6):
            consumed += 1
            yield b"x" * (2 * 1024 * 1024)
        yield f"\r\n--{boundary}--\r\n".encode()

    headers = {**ADMIN, "content-type": f"multipart/form-data; boundary={boundary}"}
    if declared is not None:
        headers["content-length"] = declared
    response = await client.post("/docs/images", headers=headers, content=chunks())
    assert response.status_code == 413
    assert consumed == (0 if declared == "999999999" else 5)


async def test_image_response_schema_matches_binary_media_types(client, users):
    """The image download advertises the four supported binary formats."""
    schema = (await client.get("/openapi.json")).json()
    content = schema["paths"]["/docs/images/{sha256}"]["get"]["responses"]["200"][
        "content"
    ]
    assert set(content) == {"image/png", "image/jpeg", "image/webp", "image/gif"}
    assert all(
        item["schema"] == {"type": "string", "format": "binary"}
        for item in content.values()
    )


async def test_image_file_limit_preserves_exact_eight_mib_boundary(client, users):
    """Multipart overhead permits an eight MiB file but not an extra byte."""
    from ge_api.routers.docs import MAX_IMAGE_BYTES

    image = io.BytesIO()
    Image.new("RGB", (1, 1), "blue").save(image, "PNG")
    data = image.getvalue().ljust(MAX_IMAGE_BYTES, b"\0")
    accepted = await client.post(
        "/docs/images", headers=ADMIN, files={"file": ("image.png", data, "image/png")}
    )
    assert accepted.status_code == 200, accepted.text
    refused = await client.post(
        "/docs/images",
        headers=ADMIN,
        files={"file": ("image.png", data + b"\0", "image/png")},
    )
    assert refused.status_code == 413


async def test_docs_errors_are_private_and_never_cached(client, users):
    """Missing documents and pre-parser rejections keep the private cache boundary."""
    missing = await client.get("/docs/pages/missing", headers=READER)
    assert missing.status_code == 404
    assert missing.headers.get("cache-control") == "private, no-store"
    oversized = await client.post(
        "/docs/images", headers={**ADMIN, "content-length": "999999999"}, content=b""
    )
    assert oversized.status_code == 413
    assert oversized.headers.get("cache-control") == "private, no-store"


async def test_image_access_requires_an_image_block_not_a_digest_mention(client, users):
    """A digest in text cannot publish an image; a later image block can."""
    content = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(content, "PNG")
    response = await client.post(
        "/docs/images",
        headers=ADMIN,
        files={"file": ("image.png", content.getvalue(), "image/png")},
    )
    assert response.status_code == 200
    sha = response.json()["sha256"]
    path = f"/docs/images/{sha}"
    text_only = await create(client, slug="mention", blocks=[block(f"Digest {sha}")])
    await publish(client, text_only)
    assert (await client.get(path, headers=READER)).status_code == 404
    actual = await create(client, slug="reference", blocks=[block(), image_block(sha)])
    await publish(client, actual)
    visible = await client.get(path, headers=READER)
    assert visible.status_code == 200 and visible.content == content.getvalue()
