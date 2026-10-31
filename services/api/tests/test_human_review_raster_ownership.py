"""Shared raster documents preserve source ownership and same-owner complete bytes."""

import base64
import re
import struct
import zlib

import pytest
import test_human_review_credential_security as native
from human_review_artifact_fixtures import use_review_request_sessions
from test_human_review_credential_security import session as credential_session
from test_human_reviews import EDITOR, OWNER, _open

from ge_api.testing import as_user

session = credential_session
RASTER_MESSAGE = (
    "Images from another run owner are unavailable. The text redline remains available."
)


def _pixel_png(secret):
    """Encode synthetic captured material as black and white pixels, not text bytes."""
    bits = [int(bit) for value in secret.encode() for bit in f"{value:08b}"]

    def chunk(kind, payload):
        """Write a complete PNG chunk with its real CRC."""
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload))
        )

    header = struct.pack(">IIBBBBB", len(bits), 1, 8, 2, 0, 0, 0)
    pixels = bytes(channel for bit in bits for channel in (255 * bit,) * 3)
    image = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
    image += chunk(b"IDAT", zlib.compress(b"\0" + pixels)) + chunk(b"IEND", b"")
    assert secret.encode() not in image
    return image


def _delivered_pngs(srcdoc):
    """Find direct raster URIs and raster URIs nested inside passive SVG data."""
    images, pending = [], [srcdoc]
    while pending:
        source = pending.pop()
        for media, encoded in re.findall(
            r"data:image/(png|svg\+xml);base64,([A-Za-z0-9+/=]+)", source
        ):
            payload = base64.b64decode(encoded)
            if media == "png":
                images.append(payload)
            else:
                pending.append(payload.decode())
    return images


@pytest.mark.parametrize(
    "asset", ["direct", "data_uri", "reused_revised", "reused_original"]
)
async def test_foreign_raster_document_refuses_without_changing_owner_bytes(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, asset
):
    """Only raster-bearing documents are refused across source-owner boundaries."""
    original_bundle = native.bundle
    secret = native._MATERIALS[0]
    image = _pixel_png(secret)

    def bundle(directory, **options):
        """Keep the native source contract while adding one accepted raster path."""
        extras = {**options["extras"], "opaque.png": image}
        if asset == "data_uri":
            extras["style.css"] += b"p{background-image:url(opaque.png)}"
            encoded = base64.b64encode(image).decode()
            options["revised"] += f'<img src="data:image/png;base64,{encoded}">'
        else:
            options["revised"] += '<img src="opaque.png">'
        if asset == "reused_revised":
            extras["graphic.svg"] = b'<svg><image href="opaque.png"/></svg>'
            options["revised"] += '<img src="opaque.png">'
        if asset == "reused_original":
            options["original"] = '<img src="opaque.png">'
        options["extras"] = extras
        return original_bundle(directory, **options)

    monkeypatch.setattr(native, "bundle", bundle)
    api_app.state.review_request_sessions = use_review_request_sessions(
        api_app, session
    )
    group_id, task_id, _ = await native._native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    path, owner = await _open(client, group_id, task_id, OWNER)
    _, peer = await _open(client, group_id, task_id, EDITOR)
    own_id = owner["candidates"][0]["candidate_id"]
    peer_id = peer["candidates"][0]["candidate_id"]
    own = await client.get(
        path + f"/candidates/{own_id}/documents/revised", headers=as_user(OWNER)
    )
    assert own.status_code == 200, own.text
    assert image in _delivered_pngs(own.json()["srcdoc"])
    if asset == "data_uri":
        assert "background-image" not in own.json()["srcdoc"]
        assert (
            "Unsupported or active CSS declarations were removed."
            in (owner["candidates"][0]["notices"])
        )
    if asset == "reused_revised":
        assert _delivered_pngs(own.json()["srcdoc"]) == [image, image]
        embedded = re.findall(
            r"data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)", own.json()["srcdoc"]
        )
        assert embedded
        assert all(
            b"<image" not in base64.b64decode(value)
            and b"opaque.png" not in base64.b64decode(value)
            for value in embedded
        )
    foreign = await client.get(
        path + f"/candidates/{peer_id}/documents/revised", headers=as_user(EDITOR)
    )
    assert foreign.status_code == 409, "foreign reviewer received pixel credential"
    assert foreign.json()["detail"] == RASTER_MESSAGE
    redline = await client.get(
        path + f"/candidates/{peer_id}/documents/redline", headers=as_user(EDITOR)
    )
    assert redline.status_code == 200, redline.text
    original = await client.get(
        path + f"/candidates/{peer_id}/documents/original", headers=as_user(EDITOR)
    )
    assert original.status_code == (409 if asset == "reused_original" else 200)
    again = await client.get(
        path + f"/candidates/{own_id}/documents/revised", headers=as_user(OWNER)
    )
    assert again.json() == own.json()
    saved = await client.put(
        path + "/decision",
        headers=as_user(OWNER),
        json={
            "presentation_id": owner["presentation_id"],
            "expected_revision": 0,
            "idempotency_key": "raster-owner-save",
            "outcome": "skip",
            "selected_candidate_ids": [],
            "notes": "retained owner image",
        },
    )
    assert saved.status_code == 200, saved.text
    public = saved.json()["candidates"][0]["identity"]["evidence"]
    assert "image_documents" not in public and "scrub_context" not in public
