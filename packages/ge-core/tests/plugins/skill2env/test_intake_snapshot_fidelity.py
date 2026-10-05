"""Source admission preserves topology, attribution and API scheduling."""

import hashlib
import threading
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from test_intake_feedback import archive_bytes, github_fixture

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.plugins.skill2env import sources
from ge_core.plugins.skill2env._upstream.bundle import load_skill_bundle


@pytest.mark.parametrize("helper", ["_json_url", "_matching_refs"])
@pytest.mark.parametrize("operation", ["download", "parse"])
async def test_metadata_spool_failure_is_an_actionable_intake_error(
    tmp_path, monkeypatch, helper, operation
):
    """Metadata I/O failures use the same error contract as source blob failures."""
    monkeypatch.setattr(sources, "intake_root", lambda: tmp_path)

    def fail(*args, **kwargs):
        """Simulate a full intake volume at the selected filesystem boundary."""
        raise OSError("disk full")

    async def failed_download(*args, **kwargs):
        """Raise the real I/O error during metadata spooling."""
        fail()

    if operation == "download":
        monkeypatch.setattr(sources, "_read_url", failed_download)
    else:
        monkeypatch.setattr(sources, "_load_json_metadata", fail)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    ) as client:
        with pytest.raises(ValueError, match="spooled"):
            await getattr(sources, helper)(client, "https://api.github.com/repos/a/b")
    assert list(tmp_path.iterdir()) == []


async def test_github_final_admission_does_not_stat_spools_on_api_loop(
    tmp_path, monkeypatch
):
    """Actual filesystem stats of downloaded source bytes stay on worker threads."""
    from pathlib import Path

    github_fixture(monkeypatch, {"skill/SKILL.md": b"Review a project."})
    loop_thread = threading.get_ident()
    source_name = hashlib.sha256(b"skill/SKILL.md").hexdigest()
    original = Path.stat
    observed = []

    def record(path, *args, **kwargs):
        """Record the actual source spool without replacing its filesystem calls."""
        if path.name == source_name:
            observed.append(threading.get_ident())
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", record)
    result = await sources.preview_github(
        LocalFileStorage(tmp_path / "store"), "https://github.com/a/b/tree/main/skill"
    )
    assert result[0].file_count == 1
    assert observed and all(thread != loop_thread for thread in observed)


async def test_uploaded_empty_directories_survive_bundle_and_storage(tmp_path):
    """Explicit empty scaffolds retain their source digest and materialized topology."""
    storage = LocalFileStorage(tmp_path / "store")
    source = (
        await sources.preview_upload(
            storage,
            archive_bytes(
                {
                    "repo/SKILL.md": b"Write a report in output/.",
                    "repo/output/": b"",
                    "repo/output/archive/": b"",
                }
            ),
        )
    )[0]
    restored = tmp_path / "restored"
    await storage.materialise_dir(source.manifest_digest, restored)
    assert (restored / "output/archive").is_dir()
    expected = tmp_path / "expected"
    (expected / "output/archive").mkdir(parents=True)
    (expected / "SKILL.md").write_bytes(b"Write a report in output/.")
    assert source.bundle_digest == load_skill_bundle(expected).digest
    assert source.file_count == 1


@pytest.mark.parametrize("kind", ["github", "upload"])
async def test_ancestor_third_party_notice_is_retained(tmp_path, monkeypatch, kind):
    """Companion third-party notices survive either source intake path verbatim."""
    files = {
        "repo/THIRD_PARTY_NOTICES.md": b"Third-party copyright notice.\r\n",
        "repo/child/SKILL.md": b"Review a project.",
    }
    storage = LocalFileStorage(tmp_path / "store")
    if kind == "github":
        github_fixture(monkeypatch, files)
        result = await sources.preview_github(
            storage, "https://github.com/a/b/tree/main/repo/child"
        )
    else:
        result = await sources.preview_upload(storage, archive_bytes(files))
    restored = tmp_path / "restored"
    await storage.materialise_dir(result[0].manifest_digest, restored)
    assert (
        restored / "source-licenses/repo/THIRD_PARTY_NOTICES.md"
    ).read_bytes() == files["repo/THIRD_PARTY_NOTICES.md"]


async def test_skillhub_retains_author_url_without_replacing_frozen_mirror(
    tmp_path, monkeypatch
):
    """Author attribution and reproducible mirror provenance remain separate."""
    path = "SkillHub/skills/selected"
    row = {
        "path": path,
        "name": "selected",
        "license": "MIT",
        "source_url": "https://github.com/original/author",
        "source_revision": "a" * 40,
    }
    monkeypatch.setattr(sources, "_catalog", AsyncMock(return_value=[row]))
    github_fixture(
        monkeypatch, {f"{path}/SKILL.md": b"Review a project."}, ref="a" * 40
    )
    result = await sources.preview_skillhub(LocalFileStorage(tmp_path / "store"), path)
    source = result[0]
    assert source.source_url == f"{sources.UPSTREAM_URL}/tree/{'a' * 40}/{path}"
    assert source.source_revision == "a" * 40
    assert source.model_dump()["original_source_url"] == row["source_url"]


@pytest.mark.parametrize("license_value", ["", "   ", " MIT "])
def test_catalog_license_is_normalized_before_preview_override(tmp_path, license_value):
    """Catalog blanks and whitespace cannot undo validated bundle normalization."""
    inventory = tmp_path / "catalog.csv"
    inventory.write_text(
        "skill_id,license,source_link,local_path\n"
        f"selected,{license_value},https://github.com/a/b,SkillHub/skills/selected/SKILL.md\n"
    )
    rows = sources._parse_catalog(inventory, "a" * 40)
    assert rows[0]["license"] == (license_value.strip() or "unknown")


async def test_empty_directories_count_again_for_each_retained_snapshot(
    tmp_path, monkeypatch
):
    """Repeated empty scaffolds count toward the retained entry limit."""
    monkeypatch.setattr(sources, "MAX_SOURCE_FILES", 5)
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    with pytest.raises(ValueError, match="aggregate.*staging.*entry limit"):
        await sources.preview_upload(
            storage,
            archive_bytes(
                {
                    "parent/SKILL.md": b"Parent workflow.",
                    "parent/child/SKILL.md": b"Child workflow.",
                    "parent/child/empty/": b"",
                }
            ),
        )
    persist.assert_not_awaited()


@pytest.mark.parametrize(
    "directory", ["source-licenses/LICENSE/", "source-licenses/LICENSE/empty/"]
)
async def test_empty_directory_cannot_be_replaced_by_an_ancestor_license(
    tmp_path, monkeypatch, directory
):
    """A retained scaffold/license collision refuses before copying or persistence."""
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    copy = Mock(wraps=sources.shutil.copy)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    monkeypatch.setattr(sources.shutil, "copy", copy)
    with pytest.raises(ValueError, match="license path collides.*directory"):
        await sources.preview_upload(
            storage,
            archive_bytes(
                {
                    "LICENSE": b"Repository notice.",
                    "skill/SKILL.md": b"Review a project.",
                    f"skill/{directory}": b"",
                }
            ),
        )
    copy.assert_not_called()
    persist.assert_not_awaited()
