"""445: a batch job's phase trees on a worker are scratch, replaced atomically and
discarded after ingest; only the runner's small files outlive the job."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.batch_scratch import discard_phase_trees, extract_phase_tree
from ge_core.harbor.batch_evidence import manifest_receipt


async def _shipped(tmp_path: Path) -> tuple[LocalFileStorage, str]:
    """A phase tree as the VM ships it: `jobs/<job>/result.json` and one trial."""
    source = tmp_path / "vm" / "grader"
    (source / "jobs" / "job" / "trial" / "artifacts").mkdir(parents=True)
    (source / "jobs" / "job" / "result.json").write_text("{}")
    (source / "jobs" / "job" / "trial" / "artifacts" / "manifest.json").write_text("[]")
    bucket = LocalFileStorage(tmp_path / "bucket")
    return bucket, (await bucket.put_dir_layered(source)).digest


class _DiesHalfway:
    def __init__(self, inner: LocalFileStorage) -> None:
        self._inner = inner

    async def get_bytes(self, digest: str) -> bytes:
        return await self._inner.get_bytes(digest)

    async def materialise_dir(self, digest: str, target: Path, *, select=None) -> None:
        (target / "jobs" / "job").mkdir(parents=True)
        (target / "jobs" / "job" / "half.json").write_text("{")
        raise OSError("bucket unreachable")


async def test_extraction_replaces_whatever_the_tree_held(tmp_path: Path) -> None:
    bucket, digest = await _shipped(tmp_path)
    target = tmp_path / "job" / "grader"
    (target / "jobs" / "job").mkdir(parents=True)
    (target / "jobs" / "job" / ".ge-live-relay-position.json").write_text("{}")

    await extract_phase_tree(bucket, digest, target)

    assert sorted(p.name for p in target.rglob("*") if p.is_file()) == [
        "manifest.json",
        "result.json",
    ]
    assert sorted(p.name for p in target.parent.iterdir()) == [
        ".grader.manifest",
        "grader",
    ]
    assert manifest_receipt(target).read_bytes() == await bucket.get_bytes(digest)


async def test_a_killed_extraction_never_looks_like_a_tree(tmp_path: Path) -> None:
    """Review I2 (445): `materialise_dir` writes in place; staged beside the target,
    a half-written tree is never found where a reader looks."""
    bucket, digest = await _shipped(tmp_path)
    target = tmp_path / "job" / "grader"
    target.parent.mkdir(parents=True)

    with pytest.raises(OSError):
        await extract_phase_tree(_DiesHalfway(bucket), digest, target)  # type: ignore[arg-type]
    assert not target.exists()

    await extract_phase_tree(bucket, digest, target)  # the retry starts clean
    assert (target / "jobs" / "job" / "result.json").is_file()
    assert not (target / "jobs" / "job" / "half.json").exists()


async def test_a_failed_extraction_keeps_the_tree_that_was_there(
    tmp_path: Path,
) -> None:
    bucket, digest = await _shipped(tmp_path)
    target = tmp_path / "job" / "agent"
    await extract_phase_tree(bucket, digest, target)

    with pytest.raises(OSError):
        await extract_phase_tree(_DiesHalfway(bucket), digest, target)  # type: ignore[arg-type]
    assert (target / "jobs" / "job" / "result.json").is_file()


async def test_discard_leaves_only_the_runners_own_files(tmp_path: Path) -> None:
    bucket, digest = await _shipped(tmp_path)
    job_dir = tmp_path / "job"
    for phase in ("agent", "grader"):
        await extract_phase_tree(bucket, digest, job_dir / phase)
    (job_dir / ".grader.extracting" / "jobs").mkdir(parents=True)  # a killed staging
    (job_dir / ".live-grader").mkdir()  # an older build's relay stash
    (job_dir / "handle.json").write_text("{}")
    (job_dir / "manifests").mkdir()  # not ours: left alone

    removed = discard_phase_trees(job_dir)

    assert sorted(removed) == [
        ".agent.manifest",
        ".grader.extracting",
        ".grader.manifest",
        ".live-grader",
        "agent",
        "grader",
    ]
    assert sorted(p.name for p in job_dir.iterdir()) == ["handle.json", "manifests"]
    assert discard_phase_trees(job_dir) == []


async def test_discard_reports_only_what_it_actually_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 8 (445): `rmtree(ignore_errors=True)` then an unconditional
    append called a tree removed that was still on disk."""
    import ge_core.batch_scratch as batch_scratch

    bucket, digest = await _shipped(tmp_path)
    job_dir = tmp_path / "job"
    for phase in ("agent", "grader"):
        await extract_phase_tree(bucket, digest, job_dir / phase)
    real = batch_scratch.shutil.rmtree

    def cannot_remove_the_grader(path, **kwargs):
        if Path(path).name != "grader":
            real(path, **kwargs)

    monkeypatch.setattr(batch_scratch.shutil, "rmtree", cannot_remove_the_grader)

    removed = discard_phase_trees(job_dir)

    assert "grader" not in removed and "agent" in removed
    assert (job_dir / "grader").is_dir()
