"""Private source uploads share immutable identity and enforce ownership.

Each test coroutine below states its intent in a function docstring.
"""

from ge_api.testing import as_user
from ge_core.harness_package import pack, unpack


async def test_upload_download_and_owner_boundary(client, users):
    """Identical uploads deduplicate per owner; strangers cannot read known versions."""
    archive = pack(
        {"se.toml": b'[harness]\nname="my-test"\n', "main.py": b"print(42)\n"}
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
    head = await client.head(f"/harnesses/versions/{version}/archive", headers=owner)
    assert head.status_code == 200
    assert head.content == b""
    for name in ("content-type", "content-length", "content-disposition"):
        assert head.headers[name] == downloaded.headers[name]
    stranger_head = await client.head(
        f"/harnesses/versions/{version}/archive", headers=as_user("dev-reviewer")
    )
    assert stranger_head.status_code == 404
    tree = await client.get(f"/harnesses/versions/{version}/tree", headers=owner)
    assert tree.status_code == 200, tree.text
    assert tree.json()["paths"] == ["main.py", "se.toml"]
    stranger = await client.get(
        f"/harnesses/versions/{version}/archive", headers=as_user("dev-reviewer")
    )
    assert stranger.status_code == 404
    assert "no-store" in first.headers["cache-control"]


async def test_upload_refuses_missing_entrypoint_module(client, users):
    """An invalid manifest creates no purportedly runnable version."""
    archive = pack(
        {"se.toml": b'[harness]\nname="bad"\nentrypoint="missing:Harness"\n'}
    )
    response = await client.post(
        "/harnesses/versions", headers=as_user("dev-contributor"), content=archive
    )
    assert response.status_code == 422
    assert "absent" in response.json()["detail"]


async def test_import_provenance_and_disconnected_access(
    session, bundle_storage, users, client
):
    """Disconnected source metadata remains owner-scoped while content stays denied."""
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
    files = {"se.toml": b'[harness]\nname="provenance"\n'}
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
    metadata = await client.get(
        f"/harnesses/versions/{first.version_id}", headers=as_user("dev-contributor")
    )
    assert metadata.status_code == 200, metadata.text
    assert metadata.json()["upstream_revision"] == "a" * 40
    stranger = await client.get(
        f"/harnesses/versions/{first.version_id}", headers=as_user("dev-reviewer")
    )
    assert stranger.status_code == 404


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


async def test_private_file_boundaries_and_src_entrypoint(client, users):
    """Every private route protects owners and selects src-layout modules."""
    owner = as_user("dev-contributor")
    archive = pack(
        {
            "se.toml": b'[harness]\nname="src-layout"\nentrypoint="main:Harness"\n',
            "src/main.py": b"print(1)\n",
            "binary.dat": b"\x00",
            "large.py": b"x" * (1024 * 1024 + 1),
        }
    )
    uploaded = await client.post("/harnesses/versions", headers=owner, content=archive)
    assert uploaded.status_code == 201, uploaded.text
    url = "/harnesses/versions/" + uploaded.json()["version_id"]
    assert (await client.get(url + "/tree", headers=owner)).json()["entrypoints"] == [
        "src/main.py"
    ]
    for suffix in ("", "/tree", "/file?path=src/main.py"):
        assert (
            await client.get(url + suffix, headers=as_user("dev-reviewer"))
        ).status_code == 404
    for path in ("binary.dat", "large.py"):
        assert (
            await client.get(url + "/file", params={"path": path}, headers=owner)
        ).status_code == 422
    secret = pack(
        {
            "se.toml": b'[harness]\nname="secret"\n',
            "main.py": b'KEY="ge-sk-0123456789ab.' + b"a" * 43 + b'"',
        }
    )
    assert (
        await client.post("/harnesses/versions", headers=owner, content=secret)
    ).status_code == 422


async def test_import_downloads_one_archive_and_enforces_tree(
    client, users, session, api_app, bundle_storage, monkeypatch
):
    """Imports retain modes; only content reads require live source permission."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from ge_api.db.tables import RepoSource
    from ge_core.github_app import TreeEntry
    from ge_core.harness_package import SourceFiles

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
    await session.commit()
    files = SourceFiles()
    files["root/se.toml"] = b'[harness]\nname="imported"\n'
    files["root/run.sh"] = b"#!/bin/sh\necho hi\n"
    files.executables.add("root/run.sh")
    entries = [
        TreeEntry(
            path=path.split("/", 1)[1],
            mode="100755" if path in files.executables else "100644",
            kind="blob",
            sha="a" * 40,
            size=len(content),
        )
        for path, content in files.items()
    ]
    github = SimpleNamespace(
        installation_token=AsyncMock(return_value="fixture"),
        repository=AsyncMock(
            return_value=SimpleNamespace(
                full_name=source.full_name, default_branch="main"
            )
        ),
        can_read=AsyncMock(return_value=True),
        head_commit=AsyncMock(return_value="a" * 40),
        tree=AsyncMock(return_value=entries),
        archive=AsyncMock(return_value=pack(files)),
    )
    api_app.state.github_app = github
    headers = as_user("dev-contributor")
    body = {"source_id": str(source.source_id)}
    response = await client.post("/harnesses/imports", headers=headers, json=body)
    assert response.status_code == 201, response.text
    from ge_core.harness_package import MAX_ARCHIVE

    github.archive.assert_awaited_once_with(
        "fixture", source.full_name, "a" * 40, MAX_ARCHIVE
    )
    from uuid import UUID

    from ge_api.db.tables import HarnessVersion
    from ge_api.services.harness_versions import version_files

    row = await session.get(HarnessVersion, UUID(response.json()["version_id"]))
    original_settings = api_app.state.api_settings
    api_app.state.api_settings = original_settings.model_copy(
        update={"harness_max_versions": 1}
    )
    github.head_commit.return_value = "b" * 40
    try:
        refused = await client.post("/harnesses/imports", headers=headers, json=body)
        assert refused.status_code == 409, refused.text
        assert "1 versions" in refused.json()["detail"]
    finally:
        api_app.state.api_settings = original_settings
        github.head_commit.return_value = "a" * 40
    imported = await version_files(bundle_storage, row)
    assert "run.sh" in imported.executables
    from ge_api.services import harness_versions

    monkeypatch.setattr(
        harness_versions, "github_app_config", Mock(return_value=object())
    )
    monkeypatch.setattr(harness_versions, "GithubApp", Mock(return_value=github))
    version_url = "/harnesses/versions/" + response.json()["version_id"]
    github.can_read.reset_mock()
    github.installation_token.reset_mock()
    metadata = await client.get(version_url, headers=headers)
    assert metadata.status_code == 200, metadata.text
    github.can_read.assert_not_awaited()
    github.installation_token.assert_not_awaited()
    stranger_metadata = await client.get(version_url, headers=as_user("dev-reviewer"))
    assert stranger_metadata.status_code == 404
    read_paths = (
        "/tree",
        "/file?path=run.sh",
        "/file?path=run.sh&raw=true",
        "/archive",
    )
    for suffix in read_paths:
        allowed = await client.get(version_url + suffix, headers=headers)
        assert allowed.status_code == 200, allowed.text
    allowed_head = await client.head(version_url + "/archive", headers=headers)
    assert allowed_head.status_code == 200
    assert allowed_head.content == b""
    stranger = await client.post(
        "/harnesses/imports", headers=as_user("dev-reviewer"), json=body
    )
    assert stranger.status_code == 404
    for kind, mode in (("blob", "120000"), ("commit", "160000")):
        github.tree.return_value = [
            TreeEntry(path="link", mode=mode, kind=kind, sha="a" * 40, size=0)
        ]
        assert (
            await client.post("/harnesses/imports", headers=headers, json=body)
        ).status_code == 422
    github.tree.return_value = entries
    github.archive.return_value = pack(
        {"root/se.toml": files["root/se.toml"], "root/run.sh": b"short"}
    )
    assert (
        await client.post("/harnesses/imports", headers=headers, json=body)
    ).status_code == 422
    import io
    import tarfile

    import sqlalchemy as sa

    archive_buffer = io.BytesIO()
    with tarfile.open(
        fileobj=archive_buffer, mode="w:gz", format=tarfile.USTAR_FORMAT
    ) as archive:
        invalid_name = tarfile.TarInfo("root/bad\udcff.py")
        invalid_name.size = 1
        archive.addfile(invalid_name, io.BytesIO(b"x"))
    github.archive.return_value = archive_buffer.getvalue()
    previous_count = await session.scalar(
        sa.select(sa.func.count()).select_from(HarnessVersion)
    )
    invalid = await client.post("/harnesses/imports", headers=headers, json=body)
    assert invalid.status_code == 422, invalid.text
    assert "surrogates not allowed" in invalid.json()["detail"]
    assert len(invalid.content) < 1024
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(HarnessVersion))
        == previous_count
    )
    github.can_read.return_value = False
    assert (
        await client.post("/harnesses/imports", headers=headers, json=body)
    ).status_code == 403
    github.can_read.reset_mock()
    github.installation_token.reset_mock()
    metadata = await client.get(version_url, headers=headers)
    assert metadata.status_code == 200, metadata.text
    github.can_read.assert_not_awaited()
    github.installation_token.assert_not_awaited()
    for suffix in read_paths:
        denied = await client.get(version_url + suffix, headers=headers)
        assert denied.status_code == 403, denied.text
        assert (
            denied.json()["detail"] == "Source repository access could not be confirmed"
        )
    denied_head = await client.head(version_url + "/archive", headers=headers)
    assert denied_head.status_code == 403
    assert denied_head.content == b""
    assert github.can_read.await_count == len(read_paths) + 1
    for call in github.can_read.await_args_list:
        assert call.args == ("fixture", source.full_name, source.github_user_id)
    listed = await client.get("/harnesses/versions", headers=headers)
    assert listed.status_code == 200
    assert any(item["version_id"] == str(row.version_id) for item in listed.json())


async def test_archive_slots_do_not_block_metadata_or_public_files(
    client, users, monkeypatch
):
    """Busy archive work leaves lightweight source browsing available."""
    from ge_api.routers import harnesses

    async def file_bytes(*args):
        """Return a small public source file without network access."""
        return b"print(42)\n"

    monkeypatch.setattr(harnesses, "source_file", file_bytes)
    owner = as_user("dev-contributor")
    uploaded = await client.post(
        "/harnesses/versions",
        headers=owner,
        content=pack({"se.toml": b'[harness]\nname="slots"\n'}),
    )
    assert uploaded.status_code == 201
    version = uploaded.json()["version_id"]
    assert harnesses._SOURCE_SLOTS.acquire(blocking=False)
    assert harnesses._SOURCE_SLOTS.acquire(blocking=False)
    try:
        for path in (
            "/harnesses/versions",
            f"/harnesses/versions/{version}",
            "/harnesses/codex/file?view=original&revision="
            + "a" * 40
            + "&path=main.py",
        ):
            response = await client.get(path, headers=owner)
            assert response.status_code == 200, response.text
        response = await client.get(
            f"/harnesses/versions/{version}/archive", headers=owner
        )
        assert response.status_code == 429
        head = await client.head(
            f"/harnesses/versions/{version}/archive", headers=owner
        )
        assert head.status_code == 429
    finally:
        harnesses._SOURCE_SLOTS.release()
        harnesses._SOURCE_SLOTS.release()


async def test_upload_and_import_scan_configured_platform_prefix(
    client, users, session, api_app, monkeypatch
):
    """Both publication transports refuse installation-specific API credentials."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.db.tables import RepoSource
    from ge_core.github_app import TreeEntry

    monkeypatch.setattr(
        api_app.state.services.settings.identity, "api_key_prefix", "acme-key-"
    )
    files = {
        "se.toml": b'[harness]\nname="unsafe-key"\n',
        "main.py": b'KEY="acme-key-012345abcdef.' + b"a" * 32 + b'"',
    }
    headers = as_user("dev-contributor")
    uploaded = await client.post(
        "/harnesses/versions", headers=headers, content=pack(files)
    )
    assert uploaded.status_code == 422, uploaded.text
    assert "credentials" in uploaded.json()["detail"]
    source = RepoSource(
        source_id=uuid4(),
        owner_id="dev-contributor",
        installation_id=123,
        github_repo_id=456,
        full_name="example/unsafe",
        default_branch="main",
        github_user_id=789,
    )
    session.add(source)
    await session.commit()
    api_app.state.github_app = SimpleNamespace(
        installation_token=AsyncMock(return_value="fixture"),
        repository=AsyncMock(
            return_value=SimpleNamespace(
                full_name=source.full_name, default_branch="main"
            )
        ),
        can_read=AsyncMock(return_value=True),
        head_commit=AsyncMock(return_value="a" * 40),
        tree=AsyncMock(
            return_value=[
                TreeEntry(
                    path=path,
                    mode="100644",
                    kind="blob",
                    sha="a" * 40,
                    size=len(content),
                )
                for path, content in files.items()
            ]
        ),
        archive=AsyncMock(
            return_value=pack(
                {"root/" + path: content for path, content in files.items()}
            )
        ),
    )
    imported = await client.post(
        "/harnesses/imports", headers=headers, json={"source_id": str(source.source_id)}
    )
    assert imported.status_code == 422, imported.text
    assert "credentials" in imported.json()["detail"]
    listed = await client.get("/harnesses/versions", headers=headers)
    assert listed.status_code == 200
    assert all(row["name"] != "unsafe-key" for row in listed.json())


async def test_upload_refuses_corrupt_deflate_and_colliding_files(client, users):
    """Malformed compression and unextractable trees produce client errors."""
    import io
    import tarfile

    corrupted = bytes.fromhex("1f8b0800000000000003") + b"\x07" + b"\0" * 8
    collision = io.BytesIO()
    with tarfile.open(fileobj=collision, mode="w:gz") as archive:
        for path in ("a/b.py", "a"):
            member = tarfile.TarInfo(path)
            member.size = 1
            archive.addfile(member, io.BytesIO(b"x"))
    for data, message in (
        (corrupted, "complete .tar.gz"),
        (collision.getvalue(), "collide"),
    ):
        response = await client.post(
            "/harnesses/versions", headers=as_user("dev-contributor"), content=data
        )
        assert response.status_code == 422, response.text
        assert message in response.json()["detail"]


async def test_source_permission_io_releases_read_transaction(
    session, users, bundle_storage, monkeypatch
):
    """Permission I/O releases reads while retaining metadata refresh and revocation."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    import pytest
    from fastapi import HTTPException

    from ge_api.db.tables import RepoSource
    from ge_api.services import harness_versions
    from ge_api.settings import ApiSettings

    source_id = uuid4()
    source = RepoSource(
        source_id=source_id,
        owner_id="dev-contributor",
        installation_id=123,
        github_repo_id=456,
        full_name="example/harness",
        default_branch="main",
        github_user_id=789,
    )
    session.add(source)
    await session.flush()
    row = await harness_versions.ingest(
        session,
        bundle_storage,
        "dev-contributor",
        {"se.toml": b'[harness]\nname="permission-io"\n'},
        source=source,
        revision="a" * 40,
    )
    version_id, digest = row.version_id, row.digest
    session.expunge_all()
    calls = []
    permitted = True

    async def token(*args):
        """Assert the initial token request does not retain the database transaction."""
        assert not session.in_transaction()
        calls.append("token")
        return "fixture"

    async def repository(*args):
        """Assert repository metadata is fetched without the database transaction."""
        assert not session.in_transaction()
        calls.append("repository")
        return SimpleNamespace(full_name="example/renamed", default_branch="develop")

    async def can_read(*args):
        """Verify permissions without a transaction and preserve live revocation."""
        assert not session.in_transaction()
        calls.append("can_read")
        return permitted

    github = SimpleNamespace(
        installation_token=AsyncMock(side_effect=token),
        repository=AsyncMock(side_effect=repository),
        can_read=AsyncMock(side_effect=can_read),
    )
    monkeypatch.setattr(
        harness_versions, "github_app_config", Mock(return_value=object())
    )
    monkeypatch.setattr(harness_versions, "GithubApp", Mock(return_value=github))
    result = await harness_versions.owned(
        session, "dev-contributor", version_id, ApiSettings()
    )
    assert result.digest == digest
    assert not session.in_transaction()
    await session.commit()
    session.expunge_all()
    refreshed = await session.get(RepoSource, source_id)
    assert (refreshed.full_name, refreshed.default_branch) == (
        "example/renamed",
        "develop",
    )
    permitted = False
    with pytest.raises(HTTPException) as denied:
        await harness_versions.owned(
            session, "dev-contributor", version_id, ApiSettings()
        )
    assert denied.value.status_code == 403
    assert not session.in_transaction()
    assert calls == ["token", "repository", "can_read"] * 2
