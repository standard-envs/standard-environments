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


async def test_search_indexes_nested_table_and_image_caption(client, users):
    """The page projection indexes validated text from real editor block shapes."""
    import json
    from pathlib import Path

    blocks = json.loads(
        (Path(__file__).parent / "fixtures/docs-editor-blocknote.json").read_text()
    )
    image = io.BytesIO()
    Image.new("RGB", (1, 1), "blue").save(image, "PNG")
    upload = await client.post(
        "/docs/images",
        headers=ADMIN,
        files={"file": ("x.png", image.getvalue(), "image/png")},
    )
    assert upload.status_code == 200
    paragraph = next(item for item in blocks if item["type"] == "paragraph")
    paragraph["children"] = [block("Nestedneedle", "nested-search")]
    table = next(item for item in blocks if item["type"] == "table")
    table["content"]["rows"][0]["cells"][0]["content"][0]["text"] = "Tableneedle"
    picture = next(item for item in blocks if item["type"] == "image")
    picture["props"].update(url=upload.json()["url"], caption="Captionneedle")
    page = await create(client, "projection", blocks=blocks, targets=[])
    await publish(client, page)
    for term in ("Nestedneedle", "Tableneedle", "Captionneedle"):
        response = await client.get("/docs/search", headers=READER, params={"q": term})
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [page["id"]]


@pytest.mark.parametrize("defect", ["overlap", "unsupported-property"])
async def test_page_write_rejects_editor_incompatible_snapshots(client, users, defect):
    """Malformed table geometry and unsupported props fail before page creation."""
    table = {
        "id": "table",
        "type": "table",
        "props": {},
        "content": {
            "type": "tableContent",
            "rows": [
                {
                    "cells": [
                        [],
                        {"type": "tableCell", "content": [], "props": {"rowspan": 2}},
                    ]
                },
                {
                    "cells": [
                        {"type": "tableCell", "content": [], "props": {"colspan": 2}}
                    ]
                },
            ],
        },
    }
    if defect == "unsupported-property":
        table["content"]["rows"][1]["cells"][0]["props"]["colspan"] = 1
        table["props"]["backgroundColor"] = "red"
    response = await client.post(
        "/docs/pages",
        headers=ADMIN,
        json={"slug": "invalid-table", "title": "Guide", "blocks": [table]},
    )
    assert response.status_code == 422
    assert (await client.get("/docs/pages?view=draft", headers=ADMIN)).json()[
        "total"
    ] == 0


async def test_reader_cannot_edit_publish_or_restore_a_draft(client, users):
    """Denied mutations preserve draft history and the published revision."""
    first = await create(client)
    await publish(client, first)
    latest = await edit(client, first, title="Private title")
    page_id = first["id"]
    content = {
        key: latest[key]
        for key in ("slug", "title", "blocks", "targets", "source_refs")
    }
    content["expected_revision_id"] = latest["revision_id"]
    edit_response = await client.put(
        f"/docs/pages/{page_id}", headers=READER, json=content
    )
    publish_response = await client.post(
        f"/docs/pages/{page_id}/publish",
        headers=READER,
        json={"expected_revision_id": latest["revision_id"]},
    )
    restore_response = await client.post(
        f"/docs/pages/{page_id}/restore",
        headers=READER,
        json={
            "expected_revision_id": latest["revision_id"],
            "revision_id": first["revision_id"],
        },
    )
    assert [
        edit_response.status_code,
        publish_response.status_code,
        restore_response.status_code,
    ] == [403, 403, 403]
    current = (
        await client.get(f"/docs/pages/by-id/{page_id}?view=draft", headers=ADMIN)
    ).json()
    assert current["revision_id"] == latest["revision_id"]
    assert current["published_revision_id"] == first["revision_id"]
    assert (await client.get(f"/docs/pages/{page_id}/history", headers=ADMIN)).json()[
        "total"
    ] == 2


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


async def test_contributor_cannot_upload_image_or_create_metadata(
    client, users, session, api_app, monkeypatch
):
    """Only operators can create documentation image objects or metadata."""
    from unittest.mock import AsyncMock

    from ge_api.db.tables.docs import DocImage

    image = io.BytesIO()
    Image.new("RGB", (1, 1), "blue").save(image, "PNG")
    put = AsyncMock()
    monkeypatch.setattr(api_app.state.services.storage, "put_bytes", put)
    response = await client.post(
        "/docs/images",
        headers=READER,
        files={"file": ("x.png", image.getvalue(), "image/png")},
    )
    assert response.status_code == 403
    put.assert_not_awaited()
    assert await session.scalar(sa.select(sa.func.count()).select_from(DocImage)) == 0


async def test_missing_upload_and_duplicate_page_target_are_rejected(client, users):
    """New drafts cannot point at missing images or claim another page's target."""
    missing = await client.post(
        "/docs/pages",
        headers=ADMIN,
        json={"slug": "missing", "title": "Missing", "blocks": [image_block()]},
    )
    assert missing.status_code == 422
    await create(client, "owner", targets=[{"key": "shared", "block_id": "intro"}])
    collision = await client.post(
        "/docs/pages",
        headers=ADMIN,
        json={
            "slug": "other",
            "title": "Other",
            "blocks": [block()],
            "targets": [{"key": "shared", "block_id": "intro"}],
        },
    )
    assert collision.status_code == 409


@pytest.mark.parametrize("field", ["title", "blocks", "source_refs"])
@pytest.mark.parametrize("bad", ["\x00", "\ud800"])
async def test_page_write_rejects_postgres_invalid_text(client, users, field, bad):
    """Invalid text cannot reach PostgreSQL or break validation error rendering."""
    import json

    body = {"slug": "invalid-text", "title": "Guide", "blocks": [block()]}
    body[field] = {
        "title": f"bad{bad}text",
        "blocks": [block(f"bad{bad}text")],
        "source_refs": [f"bad{bad}text"],
    }[field]
    response = await client.post(
        "/docs/pages",
        headers={**ADMIN, "content-type": "application/json"},
        content=json.dumps(body, ensure_ascii=True).encode(),
    )
    assert response.status_code == 422


async def test_static_image_above_pixel_limit_is_rejected(client, users, monkeypatch):
    """A single compressed frame above the pixel cap is refused before decode."""
    from ge_api.routers import docs as router

    monkeypatch.setattr(router, "MAX_IMAGE_DECODED_PIXELS", 3)
    image = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(image, "PNG")
    response = await client.post(
        "/docs/images",
        headers=ADMIN,
        files={"file": ("x.png", image.getvalue(), "image/png")},
    )
    assert response.status_code == 422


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


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/docs/pages"),
        ("PUT", "/docs/pages/00000000-0000-0000-0000-000000000001"),
    ],
)
async def test_page_write_bounds_json_before_parsing(client, users, method, path):
    """Oversized streamed JSON is rejected before the entire body is buffered."""
    consumed = 0

    async def chunks():
        """Yield more than the bounded request with no reliable length."""
        nonlocal consumed
        for _ in range(6):
            consumed += 1
            yield b"x" * (512 * 1024)

    response = await client.request(
        method,
        path,
        headers={**ADMIN, "content-type": "application/json"},
        content=chunks(),
    )
    assert response.status_code == 413
    assert consumed < 6


async def test_image_upload_takes_shared_slot_before_consuming_body(client, users):
    """An operator at the upload cap cannot buffer another image request."""
    from ge_api.deps import upload_slot

    principal = Principal(user_id="dev-admin", role=Role.ADMIN)
    held = [upload_slot(principal), upload_slot(principal)]
    for slot in held:
        await anext(slot)
    consumed = False

    async def chunks():
        """Record any attempt to consume the over-cap request."""
        nonlocal consumed
        consumed = True
        yield b"unneeded"

    try:
        response = await client.post(
            "/docs/images",
            headers={**ADMIN, "content-type": "multipart/form-data; boundary=x"},
            content=chunks(),
        )
        assert response.status_code == 429
        assert not consumed
    finally:
        for slot in held:
            await slot.aclose()


async def test_image_read_releases_database_before_storage(
    client, users, session, api_app, monkeypatch
):
    """Slow CAS reads cannot retain the authorization database connection."""
    from types import SimpleNamespace

    from ge_api.routers import docs as router

    image = io.BytesIO()
    Image.new("RGB", (1, 1), "blue").save(image, "PNG")
    uploaded = await client.post(
        "/docs/images",
        headers=ADMIN,
        files={"file": ("x.png", image.getvalue(), "image/png")},
    )
    assert uploaded.status_code == 200
    released = []

    def read(_storage, _digest, _size):
        """Inspect the caller's transaction at the storage boundary."""
        released.append(not session.in_transaction())
        return image.getvalue()

    monkeypatch.setattr(router, "read_image", read)
    response = await router.get_image(
        uploaded.json()["sha256"],
        SimpleNamespace(app=api_app),
        Principal(user_id="dev-admin", role=Role.ADMIN),
        session,
        api_app.state.services.storage,
    )
    chunks = []

    async def receive():
        """Supply a complete empty ASGI request."""
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        """Collect the body after storage has been read."""
        if message["type"] == "http.response.body":
            chunks.append(message["body"])

    await response({"type": "http"}, receive, send)
    assert b"".join(chunks) == image.getvalue()
    assert released == [True]


async def test_image_read_slot_survives_request_cancellation(api_app, monkeypatch):
    """Cancelled callers cannot free a slot while their CAS worker still runs."""
    import asyncio
    import threading

    from ge_api.routers import docs as router

    release, started_four = threading.Event(), asyncio.Event()
    count = 0
    lock = threading.Lock()
    loop = asyncio.get_running_loop()

    class ObservedSemaphore(asyncio.Semaphore):
        """Signal when the fifth request tries and obtains its slot."""

        def __init__(self):
            """Initialize the admission signals."""
            super().__init__(4)
            self.attempts = 0
            self.fifth_waiting, self.fifth_acquired = asyncio.Event(), asyncio.Event()

        async def acquire(self):
            """Observe admission without changing the underlying semaphore."""
            self.attempts += 1
            fifth = self.attempts == 5
            if fifth:
                self.fifth_waiting.set()
            result = await super().acquire()
            if fifth:
                self.fifth_acquired.set()
            return result

    def read(_storage, _digest, _size):
        """Hold each storage thread until the test permits it to finish."""
        nonlocal count
        with lock:
            count += 1
            if count == 4:
                loop.call_soon_threadsafe(started_four.set)
        release.wait()
        return b"image"

    monkeypatch.setattr(router, "read_image", read)
    slots = ObservedSemaphore()

    async def receive():
        """Supply a complete empty ASGI request."""
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        """Accept response bytes after the storage worker finishes."""
        return None

    scope = {"type": "http"}
    tasks = [
        asyncio.create_task(
            router.BoundedImageResponse(slots, None, "digest", 5, "image/png")(
                scope, receive, send
            )
        )
        for _ in range(5)
    ]
    try:
        await asyncio.wait_for(started_four.wait(), 5)
        await asyncio.wait_for(slots.fifth_waiting.wait(), 5)
        tasks[0].cancel()
        await asyncio.gather(tasks[0], return_exceptions=True)
        barrier = asyncio.Event()

        def mark_barrier():
            """Let already-scheduled admission callbacks run before checking."""
            barrier.set()

        loop.call_soon(mark_barrier)
        await barrier.wait()
        assert not slots.fifth_acquired.is_set()
        assert slots.locked()
        assert count == 4
    finally:
        release.set()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    assert count == 5
    assert slots.fifth_acquired.is_set()
    assert all(outcome is None for outcome in outcomes[1:])


@pytest.mark.parametrize("cancel_first", [False, True])
async def test_image_admission_stays_held_while_asgi_send_is_blocked(
    client, users, session, api_app, monkeypatch, cancel_first
):
    """Slow response sends hold the four image slots until delivery finishes."""
    import asyncio
    from types import SimpleNamespace

    from ge_api.routers import docs as router

    image = io.BytesIO()
    Image.new("RGB", (1, 1), "blue").save(image, "PNG")
    data = image.getvalue()
    uploaded = await client.post(
        "/docs/images", headers=ADMIN, files={"file": ("x.png", data, "image/png")}
    )
    assert uploaded.status_code == 200
    payload = data.ljust(2 * 65_536 + 123, b"x")

    def read(*_args):
        """Return known image bytes at the storage boundary."""
        return payload

    monkeypatch.setattr(router, "read_image", read)
    request = SimpleNamespace(app=api_app)
    principal = Principal(user_id="dev-admin", role=Role.ADMIN)
    responses = [
        await router.get_image(
            uploaded.json()["sha256"],
            request,
            principal,
            session,
            api_app.state.services.storage,
        )
        for _ in range(5)
    ]
    blocked, release, fifth_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    chunks: list[list[bytes]] = [[] for _ in range(5)]
    sent = 0

    async def receive():
        """Supply a complete empty ASGI request."""
        return {"type": "http.request", "body": b"", "more_body": False}

    def sender(index):
        """Capture one client's chunks while simulating ASGI backpressure."""

        async def send(message):
            """Hold each body send until the test releases the slow clients."""
            nonlocal sent
            if message["type"] == "http.response.body":
                body = message["body"]
                if body:
                    chunks[index].append(body)
                    if len(chunks[index]) == 1:
                        sent += 1
                        if sent == 4:
                            blocked.set()
                        if index == 4:
                            fifth_started.set()
                    await release.wait()

        return send

    scope = {"type": "http", "asgi": {"version": "3.0"}}
    tasks = [
        asyncio.create_task(response(scope, receive, sender(index)))
        for index, response in enumerate(responses[:4])
    ]
    fifth_attempted = asyncio.Event()

    async def fifth_response():
        """Attempt another response while all four slow sends remain held."""
        fifth_attempted.set()
        await responses[4](scope, receive, sender(4))

    try:
        await asyncio.wait_for(blocked.wait(), 5)
        assert api_app.state.docs_image_read_slots.locked()
        assert all(len(chunk) <= 65_536 for received in chunks for chunk in received)
        tasks.append(asyncio.create_task(fifth_response()))
        await fifth_attempted.wait()
        assert not chunks[4]
        if cancel_first:
            tasks[0].cancel()
            await asyncio.gather(tasks[0], return_exceptions=True)
            await asyncio.wait_for(fifth_started.wait(), 5)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert all(
        b"".join(received) == payload for received in chunks[1 if cancel_first else 0 :]
    )


async def test_missing_image_storage_fails_before_response_headers(monkeypatch):
    """A failed CAS read frees admission without sending a false success status."""
    import asyncio

    from ge_api.routers import docs as router

    slots = asyncio.Semaphore(4)
    sent = []

    def missing(*_args):
        """Simulate an unavailable CAS object before any response headers."""
        raise FileNotFoundError("missing object")

    async def receive():
        """Supply a complete empty ASGI request."""
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        """Record any response message sent before the storage error."""
        sent.append(message)

    monkeypatch.setattr(router, "read_image", missing)
    response = router.BoundedImageResponse(slots, None, "missing", 10, "image/png")
    with pytest.raises(FileNotFoundError):
        await response({"type": "http"}, receive, send)
    assert sent == []
    assert slots._value == 4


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


async def test_page_openapi_describes_actual_response_shapes(client, users):
    """Generated clients can see page, collection and revision fields."""
    schema = (await client.get("/openapi.json")).json()
    types = schema["components"]["schemas"]
    assert {"id", "slug", "revision_id", "blocks"} <= set(
        types["PageSnapshot"]["properties"]
    )
    assert {"items", "total", "limit", "offset"} <= set(
        types["PageCollection"]["properties"]
    )
    assert {"id", "page_id", "blocks", "created_by"} <= set(
        types["HistoryRevision"]["properties"]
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


async def test_docs_success_and_errors_share_the_app_cache_boundary(client, users):
    """Application middleware protects both successful and refused docs responses."""
    await create(client)
    responses = [
        await client.get("/docs/pages?view=draft", headers=ADMIN),
        await client.get("/docs/pages/missing", headers=ADMIN),
        await client.get("/docs/pages"),
    ]
    assert [response.status_code for response in responses] == [200, 404, 401]
    for response in responses:
        assert response.headers["cache-control"] == "private, no-store"
        assert "x-dev-user" in response.headers["vary"].lower()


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
