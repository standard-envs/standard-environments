"""Documentation video upload, access and byte-range contracts."""

import asyncio
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from ge_api.db.tables.docs import DocImage
from ge_api.testing import as_user
from ge_core.ports.storage import StoredObject

ADMIN = as_user("dev-admin")
READER = as_user("dev-contributor")

# The first 40 bytes of the Remotion render `motion/out/how-it-starts.mp4`, then filler.
MP4_HEAD = bytes.fromhex(
    "000000206674797069736f6d0000020069736f6d69736f32617663316d703431000026156d6f6f76"
)
MP4 = MP4_HEAD + bytes(range(256)) * 40


@pytest.fixture(autouse=True)
def authenticated_requests_only(api_app, monkeypatch):
    """Treat a request without credentials as anonymous, as production does."""
    identity = api_app.state.services.identity
    original = identity.authenticate

    async def explicit(headers):
        """Authenticate only requests that carry credentials."""
        if not any(key.lower() in {"authorization", "x-dev-user"} for key in headers):
            return None
        return await original(headers)

    monkeypatch.setattr(identity, "authenticate", explicit)


def video_block(url):
    """A BlockNote video block as the editor saves it."""
    return {
        "id": "how-it-starts",
        "type": "video",
        "props": {"url": url, "caption": "How a campaign starts"},
        "children": [],
    }


def paragraph():
    """A plain paragraph so a page has text beside its video."""
    return {
        "id": "intro",
        "type": "paragraph",
        "props": {},
        "content": [{"type": "text", "text": "Start a campaign", "styles": {}}],
        "children": [],
    }


async def upload(client, data=MP4, headers=ADMIN, size=None):
    """Send a raw video body and its declared size the way the editor's upload does."""
    return await client.post(
        f"/docs/videos?size={len(data) if size is None else size}",
        headers={**headers, "content-type": "video/mp4"},
        content=data,
    )


async def chunked(data, step=4096):
    """The body in pieces with no Content-Length, as the web bridge forwards it."""
    for start in range(0, len(data), step):
        yield data[start : start + step]


async def page_with(client, blocks, slug="campaign-video"):
    """Create and publish an operator page holding *blocks*."""
    created = await client.post(
        "/docs/pages",
        headers=ADMIN,
        json={"slug": slug, "title": "Video", "blocks": blocks, "targets": []},
    )
    assert created.status_code == 200, created.text
    page = created.json()
    published = await client.post(
        f"/docs/pages/{page['id']}/publish",
        headers=ADMIN,
        json={"expected_revision_id": page["revision_id"]},
    )
    assert published.status_code == 200, published.text


async def test_mp4_header_is_the_rendered_files_own():
    """The fixture keeps the render's real `ftyp` box, as production sends it."""
    assert MP4_HEAD[4:8] == b"ftyp" and MP4_HEAD[8:12] == b"isom"


async def test_video_is_private_until_a_published_page_references_it(client, users):
    """An uploaded video plays only for readers once published content names it."""
    response = await upload(client)
    assert response.status_code == 200, response.text
    uploaded = response.json()
    assert uploaded["content_type"] == "video/mp4"
    assert uploaded["size_bytes"] == len(MP4)
    path = f"/docs/videos/{uploaded['sha256']}"
    assert (await client.get(path)).status_code == 401
    assert (await client.get(path, headers=READER)).status_code == 404
    assert (await client.get(path, headers=ADMIN)).content == MP4
    await page_with(client, [paragraph(), video_block(uploaded["url"])])
    full = await client.get(path, headers=READER)
    assert full.status_code == 200
    assert full.content == MP4
    assert full.headers["accept-ranges"] == "bytes"


@pytest.mark.parametrize(
    ("header", "start", "end"),
    [
        ("bytes=2-9", 2, 9),
        ("bytes=10-", 10, len(MP4) - 1),
        ("bytes=-5", len(MP4) - 5, len(MP4) - 1),
    ],
)
async def test_range_requests_answer_206_with_exact_bytes(
    client, users, header, start, end
):
    """A player's range request gets exactly those bytes and their Content-Range."""
    uploaded = (await upload(client)).json()
    response = await client.get(
        f"/docs/videos/{uploaded['sha256']}", headers={**ADMIN, "range": header}
    )
    assert response.status_code == 206
    assert response.content == MP4[start : end + 1]
    assert response.headers["content-range"] == f"bytes {start}-{end}/{len(MP4)}"


async def test_range_past_the_end_is_416(client, users):
    """A range starting after the last byte is unsatisfiable and says the size."""
    uploaded = (await upload(client)).json()
    response = await client.get(
        f"/docs/videos/{uploaded['sha256']}",
        headers={**ADMIN, "range": f"bytes={len(MP4)}-"},
    )
    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{len(MP4)}"


@pytest.mark.parametrize(
    "header", ["bytes=" + "9" * 5000 + "-", "bytes=-" + "9" * 5000]
)
async def test_an_oversized_range_position_is_ignored_not_a_500(client, users, header):
    """A position past `int()`'s 4,300-digit limit gets the whole video, not a 500."""
    uploaded = (await upload(client)).json()
    response = await client.get(
        f"/docs/videos/{uploaded['sha256']}", headers={**ADMIN, "range": header}
    )
    assert response.status_code == 200
    assert response.content == MP4


async def test_bridge_shaped_upload_without_content_length_is_stored(client, users):
    """The bridge streams the body chunked, so the size comes from the query."""
    response = await client.post(
        f"/docs/videos?size={len(MP4)}",
        headers={**ADMIN, "content-type": "video/mp4"},
        content=chunked(MP4),
    )
    assert response.status_code == 200, response.text
    path = f"/docs/videos/{response.json()['sha256']}"
    assert (await client.get(path, headers=ADMIN)).content == MP4


@pytest.mark.parametrize(
    ("size", "message"),
    [
        (len(MP4_HEAD) - 4, "longer"),
        (len(MP4) - 1, "longer"),
        (len(MP4) + 1, "shorter"),
    ],
)
async def test_body_that_differs_from_its_declared_size_is_refused(
    client, users, session, size, message
):
    """A body longer or shorter than its declared size is refused and leaves no row."""
    response = await upload(client, size=size)
    assert response.status_code == 422
    assert message in response.json()["detail"]
    assert await session.scalar(sa.select(sa.func.count()).select_from(DocImage)) == 0


async def test_non_video_upload_is_refused_before_storage(
    client, users, session, api_app, monkeypatch
):
    """A body without an MP4 or WebM header is refused and never stored."""
    put = AsyncMock()
    monkeypatch.setattr(api_app.state.services.storage, "put_stream", put)
    response = await upload(client, b"\x89PNG\r\n\x1a\n" + bytes(64))
    assert response.status_code == 422
    put.assert_not_awaited()
    assert await session.scalar(sa.select(sa.func.count()).select_from(DocImage)) == 0


async def test_a_video_of_two_gib_or_more_records_its_size(
    client, users, session, api_app, monkeypatch
):
    """No bridge or API cap stops a 2 GiB video, so its row must hold that size."""
    size = 2**31 + 5

    async def put(reader, *, size, content_type=None):
        """Drain the body as storage would and report the declared size."""
        await asyncio.to_thread(reader.read)
        return StoredObject(
            digest="sha256:" + "ab" * 32, size_bytes=size, content_type=content_type
        )

    monkeypatch.setattr(api_app.state.services.storage, "put_stream", put)
    response = await upload(client, size=size)
    assert response.status_code == 200, response.text
    row = await session.get(DocImage, "ab" * 32)
    assert row is not None and row.size_bytes == size


async def test_contributor_cannot_upload_a_video(client, users, api_app, monkeypatch):
    """Only operators may add documentation videos, as with images."""
    put = AsyncMock()
    monkeypatch.setattr(api_app.state.services.storage, "put_stream", put)
    assert (await upload(client, headers=READER)).status_code == 403
    put.assert_not_awaited()


async def test_media_blocks_must_name_their_own_route(client, users):
    """A video block pointing at the image route, or the reverse, is refused."""
    uploaded = (await upload(client)).json()
    wrong = uploaded["url"].replace("/videos/", "/images/")
    response = await client.post(
        "/docs/pages",
        headers=ADMIN,
        json={"slug": "wrong-route", "title": "Wrong", "blocks": [video_block(wrong)]},
    )
    assert response.status_code == 422
    image = {**video_block(uploaded["url"]), "type": "image"}
    response = await client.post(
        "/docs/pages",
        headers=ADMIN,
        json={"slug": "wrong-kind", "title": "Wrong", "blocks": [image]},
    )
    assert response.status_code == 422


async def test_image_route_does_not_serve_a_video(client, users):
    """Video rows play from their own route; the image send deadline cuts playback."""
    uploaded = (await upload(client)).json()
    response = await client.get(f"/docs/images/{uploaded['sha256']}", headers=ADMIN)
    assert response.status_code == 404


async def test_missing_or_private_videos_are_refused_in_words_that_name_videos(
    client, users
):
    """An unknown video in a page, or a private one in a public idea, says video."""
    missing = video_block(f"/api/ge/docs/videos/{'c' * 64}")
    response = await client.post(
        "/docs/pages",
        headers=ADMIN,
        json={"slug": "missing-video", "title": "Missing", "blocks": [missing]},
    )
    assert response.status_code == 422
    assert "video" in response.json()["detail"]
    private = (await upload(client)).json()["url"]
    idea = {
        "kind": "new_page",
        "title": "Idea",
        "slug": "video-idea",
        "blocks": [video_block(private)],
    }
    denied = await client.post("/docs/proposals", headers=READER, json=idea)
    assert denied.status_code == 422
    assert "video" in denied.json()["detail"]
