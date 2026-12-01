"""Regression tests for judge-evidence opening and containment rules."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from rewardkit.models import Binary, Criterion, LLMJudge
from rewardkit.reward import Reward

from ge_criteria import verifier


def _judge_reward(evidence: Path) -> Reward:
    """Build a minimal LLMJudge reward pointing at *evidence*."""
    return Reward(
        criteria=[
            Criterion(
                name="correct",
                description="The answer is correct",
                output_format=Binary(),
            )
        ],
        judge=LLMJudge(model="openai/test-model", files=(str(evidence),)),
        name="judged",
    )


@pytest.mark.asyncio
async def test_unreadable_judge_evidence_is_errored_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PermissionError opening judge evidence marks the dimension errored."""
    evidence = tmp_path / "answer.txt"
    evidence.write_text("agent evidence")
    reward = _judge_reward(evidence)
    reward.arun = AsyncMock()
    original_open = verifier.os.open

    def denied(path: Path | str, *args, **kwargs):
        """Raise PermissionError when opening *evidence* via path or dir_fd."""
        if Path(path) == evidence or (
            kwargs.get("dir_fd") is not None and path == evidence.name
        ):
            raise PermissionError("private material")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(verifier.os, "open", denied)
    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 0
    assert "cannot read declared evidence" in (result.error or "")
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
async def test_symlinked_evidence_cannot_resolve_to_verifier_reference(
    tmp_path: Path,
) -> None:
    """Symlinked judge evidence pointing to tests/reference is refused."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reference = tmp_path / "tests" / "reference" / "answer.txt"
    reference.parent.mkdir(parents=True)
    reference.write_text("gold answer")
    evidence = workspace / "answer.txt"
    evidence.symlink_to(reference)
    reward = _judge_reward(evidence)
    reward.workspace = workspace
    reward.arun = AsyncMock()

    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 0
    assert "symbolic links are not allowed" in (result.error or "")
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
async def test_broken_host_symlink_is_unreadable_not_empty(tmp_path: Path) -> None:
    """Broken symlinked evidence outside the container is refused as unreadable."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    evidence = workspace / "answer.txt"
    evidence.symlink_to("/host/path/not-mounted-in-verifier")
    reward = _judge_reward(evidence)
    reward.workspace = workspace
    reward.arun = AsyncMock()

    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 0
    assert "symbolic links are not allowed" in (result.error or "")
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
async def test_declared_evidence_directory_rejects_contained_symlink(
    tmp_path: Path,
) -> None:
    """Directory evidence rejects any symlinked child pointing to tests/reference."""
    workspace = tmp_path / "workspace"
    evidence_dir = workspace / "evidence"
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "agent.txt").write_text("real agent evidence")
    reference = tmp_path / "tests" / "reference" / "answer.txt"
    reference.parent.mkdir(parents=True)
    reference.write_text("gold answer")
    (evidence_dir / "borrowed.txt").symlink_to(reference)
    reward = _judge_reward(evidence_dir)
    reward.workspace = workspace
    reward.arun = AsyncMock()

    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 0
    assert "symbolic links are not allowed" in (result.error or "")
    reward.arun.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
async def test_declared_evidence_directory_rejects_fifo_without_opening_or_judging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Directory evidence rejects FIFOs via lstat before calling os.open."""
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    (evidence_dir / "agent.txt").write_text("real agent evidence")
    fifo = evidence_dir / "attacker-controlled.fifo"
    os.mkfifo(fifo)
    reward = _judge_reward(evidence_dir)
    reward.workspace = tmp_path
    reward.arun = AsyncMock()
    original_open = verifier.os.open

    def refuse_blocking_open(path: Path | str, *args, **kwargs):
        """Fail test if the FIFO reaches blocking os.open."""
        if Path(path) == fifo or (
            kwargs.get("dir_fd") is not None and path == fifo.name
        ):
            raise AssertionError("special file reached the blocking open path")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(verifier.os, "open", refuse_blocking_open)

    result = await verifier.run_reward_resilient(reward)

    assert not result.succeeded
    assert result.attempts == 0
    assert "not a regular file" in (result.error or "")
    reward.arun.assert_not_awaited()


def test_open_root_dir_refuses_ancestor_symlink_swap_after_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Swapping an ancestor of resolved_root after resolve is refused."""
    from ge_criteria import _evidence

    parent = tmp_path / "holder"
    root = parent / "workspace"
    root.mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "workspace").mkdir(parents=True)
    (outside / "workspace" / "secret.txt").write_text("leaked", encoding="utf-8")

    real_check = _evidence.is_reference_path

    def swap_ancestor_after_resolve(path: Path) -> bool:
        """Swap resolved_root's parent for a symlink right before root open."""
        if path == root.resolve(strict=False) and parent.is_dir():
            parent.rename(tmp_path / "holder-old")
            parent.symlink_to(outside)
        return real_check(path)

    monkeypatch.setattr(_evidence, "is_reference_path", swap_ancestor_after_resolve)
    with (
        pytest.raises(_evidence.NotRegularFileError, match="escapes"),
        _evidence.open_root_dir(root),
    ):
        pass


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root bypasses directory 0o111 permission checks",
)
def test_open_root_dir_succeeds_through_execute_only_ancestor(tmp_path: Path) -> None:
    """Intermediate 0o111 search-only ancestor dirs still allow opening workspace."""
    from ge_criteria import _evidence

    locked_parent = tmp_path / "xonly"
    ws = locked_parent / "workspace"
    ws.mkdir(parents=True)
    (ws / "note.txt").write_text("ok", encoding="utf-8")
    os.chmod(locked_parent, 0o111)
    try:
        with (
            _evidence.open_root_dir(ws) as (_resolved, root_fd),
            _evidence.open_regular(ws / "note.txt", root=ws, root_fd=root_fd) as handle,
        ):
            assert handle.read() == b"ok"
    finally:
        os.chmod(locked_parent, 0o755)


def test_open_regular_reuses_pinned_resolved_root_for_absolute_links(
    tmp_path: Path,
) -> None:
    """Absolute in-root dir symlinks stay anchored to pinned resolved_root on swap."""
    from ge_criteria import _evidence

    ws = tmp_path / "workspace"
    other = tmp_path / "other"
    (ws / "sub").mkdir(parents=True)
    other.mkdir()
    (ws / "sub" / "note.txt").write_text("pinned-ok", encoding="utf-8")
    (ws / "abs_dir").symlink_to(ws / "sub")

    with _evidence.open_root_dir(ws) as (resolved_root, root_fd):
        ws.rename(tmp_path / "workspace-moved")
        ws.symlink_to(other)
        with _evidence.open_regular(
            ws / "abs_dir" / "note.txt",
            root=ws,
            root_fd=root_fd,
            resolved_root=resolved_root,
        ) as handle:
            assert handle.read() == b"pinned-ok"


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root bypasses directory 0o111 permission checks",
)
def test_open_regular_traverses_execute_only_subdirectory(tmp_path: Path) -> None:
    """Intermediate 0o111 search-only dirs below root allow opening leaf files."""
    from ge_criteria import _evidence

    ws = tmp_path / "workspace"
    xsub = ws / "xsub"
    xsub.mkdir(parents=True)
    (xsub / "note.txt").write_text("xdir-ok", encoding="utf-8")
    os.chmod(xsub, 0o111)
    try:
        with _evidence.open_regular(ws / "xsub" / "note.txt", root=ws) as handle:
            assert handle.read() == b"xdir-ok"
    finally:
        os.chmod(xsub, 0o755)
