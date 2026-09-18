"""445: a batch job's phase trees on a worker are scratch, replaced atomically and
discarded after ingest; only the runner's small files outlive the job."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core.batch_scratch import discard_phase_trees, extract_phase_tree

DIGEST = "sha256:" + "a" * 64


async def _archive(digest: str, into: Path) -> None:
    assert digest == DIGEST and not into.exists()
    (into / "jobs" / "job").mkdir(parents=True)
    (into / "jobs" / "job" / "result.json").write_text("{}")


async def test_extraction_replaces_whatever_the_tree_held(tmp_path: Path) -> None:
    target = tmp_path / "job" / "grader"
    (target / "jobs" / "job").mkdir(parents=True)
    (target / "jobs" / "job" / ".ge-live-relay-position.json").write_text("{}")

    await extract_phase_tree(target, DIGEST, _archive)

    assert sorted(p.name for p in target.rglob("*") if p.is_file()) == ["result.json"]
    assert [p.name for p in target.parent.iterdir()] == ["grader"]


async def test_a_killed_extraction_never_looks_like_a_tree(tmp_path: Path) -> None:
    """Review I2 (445): `materialise_dir` writes in place; staged beside the target,
    a half-written tree is never found where a reader looks."""
    target = tmp_path / "job" / "grader"
    target.parent.mkdir(parents=True)

    async def dies_halfway(digest: str, into: Path) -> None:
        (into / "jobs" / "job").mkdir(parents=True)
        (into / "jobs" / "job" / "half.json").write_text("{")
        raise OSError("bucket unreachable")

    with pytest.raises(OSError):
        await extract_phase_tree(target, DIGEST, dies_halfway)
    assert not target.exists()

    await extract_phase_tree(target, DIGEST, _archive)  # the retry starts clean
    assert (target / "jobs" / "job" / "result.json").is_file()
    assert not (target / "jobs" / "job" / "half.json").exists()


async def test_a_failed_extraction_keeps_the_tree_that_was_there(
    tmp_path: Path,
) -> None:
    target = tmp_path / "job" / "agent"
    await extract_phase_tree(target, DIGEST, _archive)

    async def unreachable(digest: str, into: Path) -> None:
        raise OSError("bucket unreachable")

    with pytest.raises(OSError):
        await extract_phase_tree(target, DIGEST, unreachable)
    assert (target / "jobs" / "job" / "result.json").is_file()


async def test_discard_leaves_only_the_runners_own_files(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    for phase in ("agent", "grader"):
        await extract_phase_tree(job_dir / phase, DIGEST, _archive)
    (job_dir / ".grader.extracting" / "jobs").mkdir(parents=True)  # a killed staging
    (job_dir / ".live-grader").mkdir()  # an older build's relay stash
    (job_dir / "handle.json").write_text("{}")
    (job_dir / "manifests").mkdir()  # not ours: left alone

    removed = discard_phase_trees(job_dir)

    assert sorted(removed) == [".grader.extracting", ".live-grader", "agent", "grader"]
    assert sorted(p.name for p in job_dir.iterdir()) == ["handle.json", "manifests"]
    assert discard_phase_trees(job_dir) == []
