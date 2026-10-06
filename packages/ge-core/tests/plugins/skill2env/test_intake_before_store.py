"""Source accounting receives exact immutable plans before any CAS persistence."""

import io
import zipfile
from unittest.mock import AsyncMock

import pytest
from test_intake_feedback import github_fixture

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import digest_bytes, encode_layer_manifest, tree_entries
from ge_core.plugins.skill2env import sources


@pytest.mark.parametrize("kind", ["upload", "github"])
@pytest.mark.parametrize("refuse", [False, True])
async def test_source_plans_cover_all_modes_and_directories_before_storage(
    tmp_path, monkeypatch, kind, refuse
):
    """Accounting sees every exact tree digest once; refusal writes no CAS object."""
    storage = LocalFileStorage(tmp_path / "cas")
    files = {
        "repo/alpha/SKILL.md": b"Review alpha.",
        "repo/alpha/scripts/check.py": b"print('alpha')\n",
        "repo/beta/SKILL.md": b"Review beta.",
    }
    expected = {}
    for name in ("alpha", "beta"):
        root = tmp_path / "expected" / name
        root.mkdir(parents=True)
        for path, content in files.items():
            prefix = f"repo/{name}/"
            if path.startswith(prefix):
                target = root / path.removeprefix(prefix)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                target.chmod(0o755 if path.endswith("check.py") else 0o644)
        if kind == "upload" and name == "alpha":
            (root / "empty/archive").mkdir(parents=True)
        expected[f"repo/{name}"] = digest_bytes(
            encode_layer_manifest(tree_entries(root))
        )
    observed = []

    async def account(planned):
        """Check the complete plan while the actual content store is still empty."""
        assert [digest async for digest in storage.iter_digests()] == []
        assert {
            source.skill_path: source.manifest_digest for source in planned
        } == expected
        assert all(source.source_kind == kind for source in planned)
        observed.append(list(planned))
        if refuse:
            raise ValueError("owner storage quota exhausted")

    if kind == "github":
        github_fixture(
            monkeypatch, files, modes={"repo/alpha/scripts/check.py": "100755"}
        )
        preview = sources.preview_github(
            storage, "https://github.com/a/b/tree/main/repo", before_store=account
        )
    else:
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            for path, content in files.items():
                entry = zipfile.ZipInfo(path)
                entry.external_attr = (
                    0o100755 if path.endswith("check.py") else 0o100644
                ) << 16
                archive.writestr(entry, content)
            archive.writestr("repo/alpha/empty/archive/", b"")
        preview = sources.preview_upload(
            storage, archive_bytes.getvalue(), before_store=account
        )
    if refuse:
        with pytest.raises(ValueError, match="quota exhausted"):
            await preview
        assert [digest async for digest in storage.iter_digests()] == []
    else:
        result = await preview
        assert observed == [result]
        for source in result:
            raw = await storage.get_bytes(source.manifest_digest)
            assert digest_bytes(raw) == expected[source.skill_path]
            restored = tmp_path / "restored" / source.name
            await storage.materialise_dir(source.manifest_digest, restored)
            if source.skill_path.endswith("alpha"):
                assert (restored / "scripts/check.py").stat().st_mode & 0o777 == 0o755
                if kind == "upload":
                    assert (restored / "empty/archive").is_dir()
    assert len(observed) == 1


@pytest.mark.parametrize("refuse", [False, True])
async def test_skillhub_accounting_receives_final_attribution(
    tmp_path, monkeypatch, refuse
):
    """SkillHub accounting records the same attributed source the caller receives."""
    path = "SkillHub/skills/selected"
    row = {
        "path": path,
        "license": "MIT",
        "source_url": "https://github.com/original/author",
        "source_revision": "a" * 40,
    }
    monkeypatch.setattr(sources, "_catalog", AsyncMock(return_value=[row]))
    github_fixture(
        monkeypatch, {f"{path}/SKILL.md": b"Review a project."}, ref="a" * 40
    )
    storage = LocalFileStorage(tmp_path / "cas")
    observed = []

    async def account(planned):
        """Confirm mirror provenance and author licensing before the first write."""
        assert [digest async for digest in storage.iter_digests()] == []
        assert len(planned) == 1
        source = planned[0]
        assert source.source_kind == "skillhub"
        assert source.license == "MIT"
        assert source.original_source_url == row["source_url"]
        assert source.source_url == f"{sources.UPSTREAM_URL}/tree/{'a' * 40}/{path}"
        observed.append(list(planned))
        if refuse:
            raise ValueError("owner storage quota exhausted")

    if refuse:
        with pytest.raises(ValueError, match="quota exhausted"):
            await sources.preview_skillhub(storage, path, before_store=account)
        assert [digest async for digest in storage.iter_digests()] == []
    else:
        result = await sources.preview_skillhub(storage, path, before_store=account)
        assert observed == [result]
        assert await storage.exists(result[0].manifest_digest)
    assert len(observed) == 1


async def test_persistence_must_match_the_accounted_manifest(tmp_path, monkeypatch):
    """A storage receipt cannot replace the immutable digest that was accounted."""
    from test_intake_feedback import archive_bytes

    storage = LocalFileStorage(tmp_path / "cas")
    original = storage.put_dir_layered
    planned = []

    async def account(items):
        """Record the actual expected immutable source before writing it."""
        planned.extend(items)

    async def wrong_receipt(directory):
        """Perform real storage but return a different content address."""
        stored = await original(directory)
        return stored.model_copy(update={"digest": "sha256:" + "f" * 64})

    monkeypatch.setattr(storage, "put_dir_layered", wrong_receipt)
    with pytest.raises(ValueError, match="differs from its accounted manifest"):
        await sources.preview_upload(
            storage, archive_bytes({"SKILL.md": b"Review work."}), before_store=account
        )
    assert len(planned) == 1
    assert await storage.exists(planned[0].manifest_digest)


async def test_cancelled_accounted_batch_finishes_every_planned_snapshot(
    tmp_path, monkeypatch
):
    """Cancellation cannot leave accounted later snapshots missing from the CAS."""
    import asyncio

    from test_intake_feedback import archive_bytes

    storage = LocalFileStorage(tmp_path / "cas")
    original = storage.put_dir_layered
    entered, release = asyncio.Event(), asyncio.Event()
    planned, written = [], []

    async def account(items):
        """Retain the complete source plan before persistence begins."""
        planned.extend(items)

    async def pause_first_receipt(directory):
        """Store actual bytes and pause acknowledgement of only the first tree."""
        stored = await original(directory)
        written.append(stored.digest)
        if len(written) == 1:
            entered.set()
            await release.wait()
        return stored

    monkeypatch.setattr(storage, "put_dir_layered", pause_first_receipt)
    pending = asyncio.create_task(
        sources.preview_upload(
            storage,
            archive_bytes(
                {"alpha/SKILL.md": b"Review alpha.", "beta/SKILL.md": b"Review beta."}
            ),
            before_store=account,
        )
    )
    try:
        async with asyncio.timeout(2):
            await entered.wait()
        assert len(planned) == 2
        assert await storage.exists(planned[0].manifest_digest)
        assert not await storage.exists(planned[1].manifest_digest)
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert written == [source.manifest_digest for source in planned]
        assert all([await storage.exists(source.manifest_digest) for source in planned])
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
