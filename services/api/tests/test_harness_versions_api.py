"""Private source uploads share immutable identity and enforce ownership."""

from ge_api.testing import as_user
from ge_core.harness_package import pack, unpack


async def test_upload_download_and_owner_boundary(client, users):
    """Identical uploads deduplicate per owner; strangers cannot read known versions."""
    archive = pack(
        {"ge.toml": b'[harness]\nname="my-test"\n', "main.py": b"print(42)\n"}
    )
    owner = as_user("dev-contributor")
    first = await client.post("/harnesses/versions", headers=owner, content=archive)
    assert first.status_code == 201, first.text
    second = await client.post("/harnesses/versions", headers=owner, content=archive)
    assert second.status_code == 201, second.text
    version = first.json()["version_id"]
    assert second.json()["version_id"] == version
    downloaded = await client.get(
        f"/harnesses/versions/{version}/archive", headers=owner
    )
    assert downloaded.status_code == 200, downloaded.text
    assert unpack(downloaded.content)["main.py"] == b"print(42)\n"
    tree = await client.get(f"/harnesses/versions/{version}/tree", headers=owner)
    assert tree.status_code == 200, tree.text
    assert tree.json()["paths"] == ["ge.toml", "main.py"]
    stranger = await client.get(
        f"/harnesses/versions/{version}/archive", headers=as_user("dev-reviewer")
    )
    assert stranger.status_code == 404
    assert "no-store" in first.headers["cache-control"]


async def test_upload_refuses_missing_entrypoint_module(client, users):
    """An invalid manifest creates no purportedly runnable version."""
    archive = pack(
        {"ge.toml": b'[harness]\nname="bad"\nentrypoint="missing:Harness"\n'}
    )
    response = await client.post(
        "/harnesses/versions", headers=as_user("dev-contributor"), content=archive
    )
    assert response.status_code == 422
    assert "absent" in response.json()["detail"]


async def test_import_provenance_and_disconnected_access(
    session, bundle_storage, users
):
    """Equal bytes retain origin; disconnecting never grants archive access."""
    from uuid import uuid4

    import pytest
    from fastapi import HTTPException

    from ge_api.db.tables import RepoSource
    from ge_api.services.harness_versions import ingest, owned
    from ge_api.settings import ApiSettings

    source = RepoSource(
        source_id=uuid4(),
        owner_id="dev-contributor",
        installation_id=123,
        github_repo_id=456,
        full_name="example/harness",
        default_branch="main",
        github_user_id=789,
    )
    session.add(source)
    await session.flush()
    files = {"ge.toml": b'[harness]\nname="provenance"\n'}
    upload = await ingest(session, bundle_storage, "dev-contributor", files)
    first = await ingest(
        session,
        bundle_storage,
        "dev-contributor",
        files,
        source=source,
        revision="a" * 40,
    )
    second = await ingest(
        session,
        bundle_storage,
        "dev-contributor",
        files,
        source=source,
        revision="b" * 40,
    )
    assert len({upload.version_id, first.version_id, second.version_id}) == 3
    assert upload.digest == first.digest == second.digest
    await session.delete(source)
    await session.commit()
    with pytest.raises(HTTPException) as refusal:
        await owned(session, "dev-contributor", first.version_id, ApiSettings())
    assert refusal.value.status_code == 403
    assert "disconnected" in refusal.value.detail


async def test_original_archive_targets_underlying_repository(client):
    """Downloading Codex source resolves to Codex, not to the Harbor wrapper fork."""
    revision = "a" * 40
    response = await client.get(
        f"/harnesses/codex/archive?revision={revision}",
        headers=as_user("dev-contributor"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == (
        f"https://github.com/openai/codex/archive/{revision}.tar.gz"
    )
    invalid = await client.get(
        "/harnesses/codex/archive?revision=main", headers=as_user("dev-contributor")
    )
    assert invalid.status_code == 422


async def test_installed_harness_archive_contains_implementation(client):
    """Terminus downloads its implementation without private GitHub access."""
    from ge_api.services.harness_sources import installed_harbor_source

    revision, source = installed_harbor_source()
    response = await client.get(
        f"/harnesses/terminus-2/archive?revision={revision}",
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 200
    path = "src/harbor/agents/terminus_2/terminus_2.py"
    assert unpack(response.content)[path] == source[path]
    assert "attachment" in response.headers["content-disposition"]
