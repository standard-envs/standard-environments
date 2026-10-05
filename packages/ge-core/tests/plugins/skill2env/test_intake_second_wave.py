"""Intake refuses remapped license conflicts before copying source snapshots."""

from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from test_intake_feedback import archive_bytes, github_fixture

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.plugins.skill2env import sources


@pytest.mark.parametrize(
    "asset_path",
    ["source-licenses/repo", "source-licenses/repo/LICENSE/asset.bin"],
)
async def test_uploaded_license_hierarchy_collision_precedes_copy_and_storage(
    tmp_path, monkeypatch, asset_path
):
    """An injected license cannot be the ancestor or descendant of a source file."""
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    copy = Mock(wraps=sources.shutil.copy)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    monkeypatch.setattr(sources.shutil, "copy", copy)
    with pytest.raises(ValueError, match="source license path collides"):
        await sources.preview_upload(
            storage,
            archive_bytes(
                {
                    "repo/LICENSE": b"Original ancestor license.\r\n",
                    "repo/skill/SKILL.md": b"Review a project.",
                    f"repo/skill/{asset_path}": b"Selected binary asset.\x00",
                }
            ),
        )
    copy.assert_not_called()
    persist.assert_not_awaited()
    assert not any(path.is_file() for path in (tmp_path / "store").rglob("*"))


@pytest.mark.parametrize(
    "asset_path",
    ["source-licenses/repo/LICENSE.txt", "source-licenses/repo/assets/reference.bin"],
)
async def test_uploaded_license_siblings_preserve_all_original_bytes(
    tmp_path, asset_path
):
    """Compatible remapped directories retain licenses and selected assets exactly."""
    license_bytes = b"Original ancestor license.\r\nCopyright owner.\n"
    own_license = b"Selected skill license.\r\n"
    asset = b"\x00Original binary asset.\xff"
    skill = b"Review a project."
    storage = LocalFileStorage(tmp_path / "store")
    result = await sources.preview_upload(
        storage,
        archive_bytes(
            {
                "repo/LICENSE": license_bytes,
                "repo/skill/LICENSE": own_license,
                "repo/skill/SKILL.md": skill,
                f"repo/skill/{asset_path}": asset,
            }
        ),
    )
    assert len(result) == 1 and result[0].skill_path == "repo/skill"
    restored = tmp_path / "restored"
    await storage.materialise_dir(result[0].manifest_digest, restored)
    assert (restored / "source-licenses/repo/LICENSE").read_bytes() == license_bytes
    assert (restored / "LICENSE").read_bytes() == own_license
    assert (restored / asset_path).read_bytes() == asset
    assert (restored / "SKILL.md").read_bytes() == skill
    assert result[0].file_count == 4


async def test_aggregate_nested_snapshot_budget_refuses_before_next_copy(
    tmp_path, monkeypatch
):
    """Repeated descendant assets cannot multiply retained spools past the bound."""
    budget = 256
    monkeypatch.setattr(sources, "MAX_SOURCE_BYTES", budget)
    intake = tmp_path / "intake"
    intake.mkdir()
    monkeypatch.setattr(sources, "intake_root", lambda: intake)
    files = {
        "parent/SKILL.md": b"Read child/asset.bin.",
        "parent/child/SKILL.md": b"Child workflow.",
        "parent/child/asset.bin": b"x" * 160,
    }
    assert sum(map(len, files.values())) <= budget
    copied = []
    original_copy = sources.shutil.copy

    def track_copy(source, destination):
        """Record actual copied bytes and their owned spool destinations."""
        copied.append((source.stat().st_size, destination))
        return original_copy(source, destination)

    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    monkeypatch.setattr(sources.shutil, "copy", track_copy)
    with pytest.raises(ValueError, match="aggregate.*staging.*limit"):
        await sources.preview_upload(storage, archive_bytes(files))
    assert sum(size for size, _ in copied) == sum(map(len, files.values()))
    assert sum(size for size, _ in copied) <= budget
    assert all(not path.exists() for _, path in copied)
    assert list(intake.iterdir()) == []
    persist.assert_not_awaited()
    assert not any(path.is_file() for path in (tmp_path / "store").rglob("*"))


@pytest.mark.parametrize("extra_budget", [0, 1])
async def test_aggregate_budget_keeps_nested_referenced_assets(
    tmp_path, monkeypatch, extra_budget
):
    """Recursive parent assets remain intact when all retained snapshots fit."""
    files = {
        "parent/SKILL.md": b"Read child/asset.bin.",
        "parent/child/SKILL.md": b"Child workflow.",
        "parent/child/asset.bin": b"\x00Referenced asset.\xff",
    }
    staged_bytes = sum(map(len, files.values())) + sum(
        len(content) for name, content in files.items() if "/child/" in name
    )
    monkeypatch.setattr(sources, "MAX_SOURCE_BYTES", staged_bytes + extra_budget)
    storage = LocalFileStorage(tmp_path / "store")
    result = await sources.preview_upload(storage, archive_bytes(files))
    assert {source.skill_path for source in result} == {"parent", "parent/child"}
    assert sum(source.size_bytes for source in result) == staged_bytes
    for index, source in enumerate(result):
        restored = tmp_path / f"restored-{index}"
        await storage.materialise_dir(source.manifest_digest, restored)
        prefix = source.skill_path + "/"
        for name, content in files.items():
            if name.startswith(prefix):
                assert (restored / name.removeprefix(prefix)).read_bytes() == content


async def test_aggregate_budget_preserves_separate_small_skills(tmp_path, monkeypatch):
    """Separate bounded skills do not lose admission to the aggregate limit."""
    files = {"a/SKILL.md": b"First workflow.", "b/SKILL.md": b"Second workflow."}
    monkeypatch.setattr(sources, "MAX_SOURCE_BYTES", sum(map(len, files.values())))
    result = await sources.preview_upload(
        LocalFileStorage(tmp_path / "store"), archive_bytes(files)
    )
    assert {source.skill_path for source in result} == {"a", "b"}


@pytest.mark.parametrize("host", ["GitHub.com", "github.com:443", "GITHUB.COM:443"])
def test_github_origin_normalizes_host_and_default_port(host):
    """Equivalent HTTPS origins retain exactly the selected repository and path."""
    assert sources.github_location(f"https://{host}/a/b/tree/main/skill") == (
        "a",
        "b",
        "main",
        "skill",
    )


@pytest.mark.parametrize(
    "host",
    ["github.com:444", "github.com:bad", "user@github.com", "github.com.evil.test"],
)
def test_github_origin_refuses_noncanonical_access(host):
    """Hostname normalization never admits credentials or another origin."""
    with pytest.raises(ValueError):
        sources.github_location(f"https://{host}/a/b")


async def test_injected_license_count_refuses_before_copy_or_storage(
    tmp_path, monkeypatch
):
    """Final license remapping is bounded before any snapshot file is copied."""
    monkeypatch.setattr(sources, "MAX_SOURCE_FILES", 3)
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    copy = Mock(wraps=sources.shutil.copy)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    monkeypatch.setattr(sources.shutil, "copy", copy)
    with pytest.raises(ValueError, match="source limits"):
        await sources.preview_upload(
            storage,
            archive_bytes(
                {
                    "source-licenses/skill/SKILL.md": b"Review the project.",
                    "source-licenses/skill/a": b"a",
                    "source-licenses/skill/b": b"b",
                }
            ),
        )
    copy.assert_not_called()
    persist.assert_not_awaited()


async def test_deep_github_path_uses_bounded_ref_requests(tmp_path, monkeypatch):
    """A deep folder resolves without a commit request per path component."""
    folder = "/".join(["folder"] * 20)
    requests = github_fixture(
        monkeypatch, {f"{folder}/SKILL.md": b"Review the project."}
    )
    result = await sources.preview_github(
        LocalFileStorage(tmp_path / "store"),
        f"https://github.com/a/b/tree/main/{folder}",
    )
    assert result[0].skill_path == folder
    assert sum("/commits/" in url for url in requests) == 1
    assert sum("/matching-refs/" in url for url in requests) == 2


@pytest.mark.parametrize("changed", ["skill/SKILL.md", "LICENSE"])
async def test_same_size_blob_mismatch_refuses_before_storage(
    tmp_path, monkeypatch, changed
):
    """Both selected and ancestor license bytes match their pinned Git blobs."""
    files = {"skill/SKILL.md": b"Review the project.", "LICENSE": b"Copyright owner."}
    github_fixture(monkeypatch, files)
    original = sources._read_url

    async def corrupt(client, url, limit, destination):
        """Replace downloaded bytes without changing the reported length."""
        size = await original(client, url, limit, destination)
        if "raw.githubusercontent.com" in url and url.endswith("/" + changed):
            destination.write_bytes(b"x" * size)
        return size

    monkeypatch.setattr(sources, "_read_url", corrupt)
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    with pytest.raises(ValueError, match="blob.*inventory"):
        await sources.preview_github(storage, "https://github.com/a/b/tree/main/skill")
    persist.assert_not_awaited()


async def test_license_spool_failure_is_actionable(tmp_path, monkeypatch):
    """Ancestor license I/O failures retain the same intake error and cleanup."""
    github_fixture(
        monkeypatch, {"skill/SKILL.md": b"Review.", "LICENSE": b"Original license."}
    )
    original = sources._read_url

    async def fail_license(client, url, limit, destination):
        """Simulate an exhausted local intake volume only for the license."""
        if "raw.githubusercontent.com" in url and url.endswith("/LICENSE"):
            raise OSError("local volume full")
        return await original(client, url, limit, destination)

    intake = tmp_path / "intake"
    intake.mkdir()
    monkeypatch.setattr(sources, "intake_root", lambda: intake)
    monkeypatch.setattr(sources, "_read_url", fail_license)
    with pytest.raises(ValueError, match="GitHub source could not be spooled"):
        await sources.preview_github(
            LocalFileStorage(tmp_path / "store"),
            "https://github.com/a/b/tree/main/skill",
        )
    assert list(intake.iterdir()) == []


@pytest.mark.parametrize("namespace", ["heads", "tags"])
async def test_slash_ref_inventory_preserves_longest_boundary(
    tmp_path, monkeypatch, namespace
):
    """Branch and tag inventories retain slash names with the same folder prefix."""
    requests = github_fixture(
        monkeypatch,
        {"skill/SKILL.md": b"Review."},
        ref="release/v1/final",
        namespace=namespace,
    )
    result = await sources.preview_github(
        LocalFileStorage(tmp_path / "store"),
        "https://github.com/a/b/tree/release/v1/final/skill",
    )
    assert result[0].skill_path == "skill"
    assert sum("/commits/" in url for url in requests) == 1
    assert sum("/matching-refs/" in url for url in requests) == 2


@pytest.mark.parametrize("ref", ["HEAD", "a" * 40])
async def test_direct_frozen_or_default_ref_keeps_folder(tmp_path, monkeypatch, ref):
    """Default and immutable commit imports need no branch inventory."""
    requests = github_fixture(monkeypatch, {"skill/SKILL.md": b"Review."}, ref=ref)
    result = await sources.preview_github(
        LocalFileStorage(tmp_path / "store"), f"https://github.com/a/b/tree/{ref}/skill"
    )
    assert result[0].skill_path == "skill"
    assert result[0].source_revision == "a" * 40
    assert sum("/commits/" in url for url in requests) == 1
    assert not any("/matching-refs/" in url for url in requests)


@pytest.mark.parametrize(
    "payload",
    [{"ref": "refs/heads/main"}, [{"ref": 123}], [{"ref": "refs/heads/main"}] * 4],
)
async def test_ref_inventory_refuses_invalid_or_excessive_entries(
    tmp_path, monkeypatch, payload
):
    """Malformed and oversized inventories never become partial ref selections."""
    monkeypatch.setattr(sources, "MAX_SOURCE_FILES", 3)
    intake = tmp_path / "intake"
    intake.mkdir()
    monkeypatch.setattr(sources, "intake_root", lambda: intake)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        with pytest.raises(ValueError, match="ref inventory|ref metadata"):
            await sources._matching_refs(
                client, "https://api.github.com/repos/a/b/git/matching-refs/heads/main"
            )
    assert list(intake.iterdir()) == []


async def test_license_chmod_failure_is_actionable(tmp_path, monkeypatch):
    """Downloaded license permission failures are mapped before source persistence."""
    github_fixture(
        monkeypatch, {"skill/SKILL.md": b"Review.", "LICENSE": b"Original license."}
    )
    original = sources.Path.chmod

    def fail_license(path, mode, *args, **kwargs):
        """Fail only the downloaded ancestor license permission operation."""
        if path.name.startswith("license-"):
            raise OSError("local volume failed")
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(sources.Path, "chmod", fail_license)
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    with pytest.raises(ValueError, match="GitHub source could not be spooled"):
        await sources.preview_github(storage, "https://github.com/a/b/tree/main/skill")
    persist.assert_not_awaited()


@pytest.mark.parametrize("folder", ["skills", "collections/skills"])
async def test_github_collection_preserves_distinct_license_levels(
    tmp_path, monkeypatch, folder
):
    """Collection selection keeps repository, collection and child notices distinct."""
    repo_license = b"Repository copyright.\r\n"
    collection_license = b"Collection copyright.\r\n"
    own_license = b"Child copyright.\r\n"
    skill = b"Review a project."
    github_fixture(
        monkeypatch,
        {
            "LICENSE": repo_license,
            f"{folder}/LICENSE": collection_license,
            f"{folder}/child/LICENSE": own_license,
            f"{folder}/child/SKILL.md": skill,
        },
    )
    storage = LocalFileStorage(tmp_path / "store")
    result = await sources.preview_github(
        storage, f"https://github.com/a/b/tree/main/{folder}"
    )
    assert len(result) == 1 and result[0].skill_path == f"{folder}/child"
    restored = tmp_path / "restored"
    await storage.materialise_dir(result[0].manifest_digest, restored)
    assert (restored / "source-licenses/LICENSE").read_bytes() == repo_license
    assert (
        restored / f"source-licenses/{folder}/LICENSE"
    ).read_bytes() == collection_license
    assert (restored / "LICENSE").read_bytes() == own_license
    assert (restored / "SKILL.md").read_bytes() == skill
    assert result[0].file_count == 4
    assert result[0].size_bytes == sum(
        map(len, (repo_license, collection_license, own_license, skill))
    )
