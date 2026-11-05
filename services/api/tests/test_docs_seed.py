"""Private, idempotent import of checked-in documentation guides."""

import json
from pathlib import Path

import pytest
from test_docs_pages import ADMIN, READER, block, edit, publish


@pytest.fixture(autouse=True)
def authenticated_requests_only(api_app, monkeypatch):
    """Exercise the real identity checks without the dev anonymous fallback."""
    identity = api_app.state.services.identity
    original = identity.authenticate

    async def explicit(headers):
        """Pass only requests that supply credentials to the dev provider."""
        if not any(key.lower() in {"authorization", "x-dev-user"} for key in headers):
            return None
        return await original(headers)

    monkeypatch.setattr(identity, "authenticate", explicit)


async def test_import_is_idempotent_and_private(client, users):
    """Reimport retains all seven draft identities and does not publish them."""
    assert (await client.post("/docs/seed", headers=READER)).status_code == 403
    first = await client.post("/docs/seed", headers=ADMIN)
    assert first.status_code == 200, first.text
    created = first.json()["created"]
    assert len(created) == 7
    edited = await edit(client, created[0], title="Private operator edit")
    repeated = await client.post("/docs/seed", headers=ADMIN)
    assert repeated.json() == {
        "created": [],
        "skipped": 7,
        "existing": [p["id"] for p in created],
    }
    current = await client.get(
        f"/docs/pages/by-id/{created[0]['id']}?view=draft", headers=ADMIN
    )
    assert current.json()["revision_id"] == edited["revision_id"]
    assert current.json()["title"] == "Private operator edit"
    assert (await client.get("/docs/pages", headers=READER)).json()["total"] == 0


async def test_import_respects_historical_published_alias(client, users):
    """A renamed published guide keeps its identity and operator-authored draft."""
    original = (await client.post("/docs/seed", headers=ADMIN)).json()["created"][0]
    await publish(client, original)
    renamed = await edit(
        client, original, slug="renamed-seed-guide", title="Operator title"
    )
    await publish(client, renamed)
    repeated = await client.post("/docs/seed", headers=ADMIN)
    assert repeated.json()["created"] == []
    assert repeated.json()["existing"][0] == original["id"]
    current = await client.get(
        f"/docs/pages/by-id/{original['id']}?view=draft", headers=ADMIN
    )
    assert current.json()["revision_id"] == renamed["revision_id"]
    assert current.json()["title"] == "Operator title"


async def test_import_resolves_renamed_parent_for_new_child(client, users, monkeypatch):
    """A historical parent slug still resolves to its original stable identity."""
    from ge_api.services import docs_seed

    source = [{"slug": "seed-parent", "title": "Parent", "blocks": [block()]}]
    seed_path = Path(docs_seed.__file__).parents[1] / "docs_seed.json"
    original_read = Path.read_text

    def seed_source(path, *args, **kwargs):
        """Use the evolving test source only at the configured seed path."""
        return (
            json.dumps(source)
            if path == seed_path
            else original_read(path, *args, **kwargs)
        )

    monkeypatch.setattr(Path, "read_text", seed_source)
    parent = (await client.post("/docs/seed", headers=ADMIN)).json()["created"][0]
    await publish(client, parent)
    await publish(client, await edit(client, parent, slug="renamed-parent"))
    source.append(
        {
            "slug": "seed-child",
            "title": "Child",
            "parent_slug": "seed-parent",
            "blocks": [block()],
        }
    )
    result = await client.post("/docs/seed", headers=ADMIN)
    assert result.status_code == 200, result.text
    assert result.json()["existing"] == [parent["id"]]
    assert result.json()["created"][0]["parent_id"] == parent["id"]
