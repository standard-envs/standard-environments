"""Harness upload schema, private downloads, and paginated library contracts."""

from datetime import UTC, datetime
from urllib.parse import unquote
from uuid import UUID

import pytest
from fastapi import FastAPI

from ge_api.db.tables import HarnessVersion
from ge_api.routers import harnesses
from ge_api.testing import as_user
from ge_core.harness_package import pack


def test_upload_declares_binary_gzip_body():
    """Generated clients see the raw archive body rather than a bodyless POST."""
    app = FastAPI()
    app.include_router(harnesses.router)
    operation = app.openapi()["paths"]["/harnesses/versions"]["post"]
    assert operation["requestBody"] == {
        "required": True,
        "content": {
            "application/gzip": {"schema": {"type": "string", "format": "binary"}}
        },
    }


async def test_versions_pagination_reaches_all_owned_rows(client, session, users):
    """Stable tie ordering exposes all owned versions beyond the first 200."""
    created = datetime(2026, 1, 1, tzinfo=UTC)
    for number in range(1, 202):
        session.add(
            HarnessVersion(
                version_id=UUID(int=number),
                owner_id="dev-contributor",
                name=f"item-{number:03}",
                digest="sha256:" + "a" * 64,
                size_bytes=1,
                provenance="upload",
                created_at=created,
            )
        )
    session.add(
        HarnessVersion(
            version_id=UUID(int=999),
            owner_id="dev-reviewer",
            name="someone-else",
            digest="sha256:" + "b" * 64,
            size_bytes=1,
            provenance="upload",
            created_at=created,
        )
    )
    await session.commit()
    headers = as_user("dev-contributor")
    first = await client.get("/harnesses/versions", headers=headers)
    last = await client.get("/harnesses/versions?offset=200", headers=headers)
    assert first.status_code == last.status_code == 200
    ids = [row["version_id"] for row in first.json() + last.json()]
    assert ids == [str(UUID(int=number)) for number in range(201, 0, -1)]
    page = await client.get("/harnesses/versions?limit=2&offset=1", headers=headers)
    assert [row["version_id"] for row in page.json()] == ids[1:3]
    matched = await client.get(
        "/harnesses/versions?q=ITEM-001&limit=2", headers=headers
    )
    assert [row["name"] for row in matched.json()] == ["item-001"]
    literal = await client.get(
        "/harnesses/versions", params={"q": "%"}, headers=headers
    )
    assert literal.json() == []
    for params in ({"offset": -1}, {"limit": 0}, {"limit": 201}, {"q": "x" * 201}):
        refused = await client.get(
            "/harnesses/versions", params=params, headers=headers
        )
        assert refused.status_code == 422, refused.text


@pytest.mark.parametrize(
    "path,content",
    [
        ("binary.bin", b"\x00\xff\x80"),
        ("large.py", b"x" * (1024 * 1024 + 1)),
        ("données.txt", b"\xff\xfe"),
    ],
    ids=["binary", "large", "non-utf8"],
)
async def test_private_raw_download_preserves_bytes_and_owner_boundary(
    client, users, path, content
):
    """Download exact owned bytes even when preview is unavailable."""
    owner = as_user("dev-contributor")
    uploaded = await client.post(
        "/harnesses/versions",
        headers=owner,
        content=pack(
            {
                "se.toml": b'[harness]\nname="raw-download"\n',
                path: content,
            }
        ),
    )
    assert uploaded.status_code == 201, uploaded.text
    url = f"/harnesses/versions/{uploaded.json()['version_id']}/file"
    preview = await client.get(url, params={"path": path}, headers=owner)
    assert preview.status_code == 422, preview.text
    raw = await client.get(url, params={"path": path, "raw": "true"}, headers=owner)
    assert raw.status_code == 200, raw.text
    assert raw.content == content
    assert raw.headers["content-type"] == "application/octet-stream"
    assert raw.headers["x-content-type-options"] == "nosniff"
    assert raw.headers["content-disposition"].startswith(
        "attachment; filename=\"source\"; filename*=UTF-8''"
    )
    assert unquote(raw.headers["content-disposition"].split("UTF-8''", 1)[1]) == path
    assert "\n" not in raw.headers["content-disposition"]
    stranger = await client.get(
        url, params={"path": path, "raw": "true"}, headers=as_user("dev-reviewer")
    )
    assert stranger.status_code == 404
