"""Shared vector documents preserve image ownership without changing owner geometry."""

import base64
import re

import pytest
import test_human_review_credential_security as native
from human_review_artifact_fixtures import use_review_request_sessions
from test_human_review_credential_security import session as credential_session
from test_human_reviews import EDITOR, OWNER, _open

from ge_api.testing import as_user

session = credential_session
IMAGE_MESSAGE = (
    "Images from another run owner are unavailable. The text redline remains available."
)


def _geometry(secret):
    """Encode synthetic registered material in numeric rectangle positions only."""
    rectangles = "".join(
        f'<rect x="{value}" y="{index}" width="1" height="1"/>'
        for index, value in enumerate(secret.encode())
    )
    return f'<svg viewBox="0 0 256 256">{rectangles}</svg>'


def _recover_geometry(srcdoc):
    """Recover authored values from inline and externally embedded passive SVG."""
    sources = [srcdoc]
    for encoded in re.findall(r"data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)", srcdoc):
        sources.append(base64.b64decode(encoded).decode())
    points = [
        (int(index), int(value))
        for source in sources
        for value, index in re.findall(r'<rect x="(\d+)" y="(\d+)"', source)
    ]
    return bytes(value for _, value in sorted(points)).decode()


@pytest.mark.parametrize("embedding", ["inline", "external"])
async def test_foreign_vector_geometry_is_owner_bound(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, embedding
):
    """Delivered vector geometry stays complete for owners and private to peers."""
    original_bundle = native.bundle
    secret = native._MATERIALS[0]
    geometry = _geometry(secret)
    assert secret not in geometry

    def bundle(directory, **options):
        """Add vector-only evidence through the native source and storage contract."""
        if embedding == "inline":
            options["revised"] += geometry
        else:
            options["extras"] = {**options["extras"], "geometry.svg": geometry.encode()}
            options["revised"] += '<img src="geometry.svg">'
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
    assert _recover_geometry(own.json()["srcdoc"]) == secret
    foreign = await client.get(
        path + f"/candidates/{peer_id}/documents/revised", headers=as_user(EDITOR)
    )
    assert foreign.status_code == 409, "foreign reviewer received vector credential"
    assert foreign.json()["detail"] == IMAGE_MESSAGE
    redline = await client.get(
        path + f"/candidates/{peer_id}/documents/redline", headers=as_user(EDITOR)
    )
    assert redline.status_code == 200, redline.text
    assert secret not in redline.text
    again = await client.get(
        path + f"/candidates/{own_id}/documents/revised", headers=as_user(OWNER)
    )
    assert again.status_code == 200 and again.json() == own.json()
