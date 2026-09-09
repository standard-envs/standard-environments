"""233a: `ge_core.build_info` -- provenance facts, never a launch decision."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ge_core import build_info


def _repo(tmp_path: Path, *, commits: int = 1) -> tuple[Path, list[str]]:
    """A throwaway git repo with `commits` commits; returns (dir, [sha, ...])."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    shas = []
    for i in range(commits):
        (repo / "f.txt").write_text(str(i))
        subprocess.run(["git", "add", "f.txt"], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "--quiet", "-m", f"commit {i}"], cwd=repo, check=True
        )
        shas.append(
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        )
    return repo, shas


def test_checkout_dir_is_none_outside_any_git_repo(tmp_path: Path) -> None:
    bare = tmp_path / "no-git"
    bare.mkdir()
    assert build_info.checkout_dir(bare) is None


def test_checkout_dir_is_the_repo_when_one_exists(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    assert build_info.checkout_dir(repo) == repo


def test_worker_source_commit_prefers_the_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_SOURCE_COMMIT", "ABCDEF")
    assert build_info.worker_source_commit(cwd=tmp_path) == "abcdef"


def test_worker_source_commit_falls_back_to_git_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GE_SOURCE_COMMIT", raising=False)
    repo, shas = _repo(tmp_path)
    assert build_info.worker_source_commit(cwd=repo) == shas[-1]


def test_worker_source_commit_is_none_with_neither_env_nor_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GE_SOURCE_COMMIT", raising=False)
    bare = tmp_path / "no-git"
    bare.mkdir()
    assert build_info.worker_source_commit(cwd=bare) is None


def test_is_ancestor_true_for_an_earlier_commit(tmp_path: Path) -> None:
    repo, shas = _repo(tmp_path, commits=2)
    assert build_info.is_ancestor(shas[0], shas[1], cwd=repo) is True


def test_is_ancestor_false_for_a_later_commit(tmp_path: Path) -> None:
    repo, shas = _repo(tmp_path, commits=2)
    assert build_info.is_ancestor(shas[1], shas[0], cwd=repo) is False


def test_is_ancestor_is_none_when_a_commit_is_unknown_to_the_checkout(
    tmp_path: Path,
) -> None:
    repo, shas = _repo(tmp_path, commits=1)
    assert build_info.is_ancestor("f" * 40, shas[0], cwd=repo) is None


def test_is_ancestor_is_none_without_a_checkout(tmp_path: Path) -> None:
    bare = tmp_path / "no-git"
    bare.mkdir()
    assert build_info.is_ancestor("a" * 40, "b" * 40, cwd=bare) is None


def test_provenance_warning_is_none_when_worker_commit_is_unknown() -> None:
    assert build_info.provenance_warning("image-sha", None) is None


def test_provenance_warning_is_none_when_image_commit_is_unknown() -> None:
    assert build_info.provenance_warning(None, "worker-sha") is None


def test_provenance_warning_is_none_for_a_matching_commit() -> None:
    assert build_info.provenance_warning("same-sha", "same-sha") is None


def test_provenance_warning_is_none_for_a_proven_ancestor(tmp_path: Path) -> None:
    repo, shas = _repo(tmp_path, commits=2)
    assert build_info.provenance_warning(shas[0], shas[1], cwd=repo) is None


def test_provenance_warning_names_both_commits_for_a_proven_non_ancestor(
    tmp_path: Path,
) -> None:
    repo, shas = _repo(tmp_path, commits=2)
    warning = build_info.provenance_warning(shas[1], shas[0], cwd=repo)
    assert warning is not None
    assert shas[1] in warning and shas[0] in warning


def test_provenance_warning_is_none_when_ancestry_is_inconclusive(
    tmp_path: Path,
) -> None:
    bare = tmp_path / "no-git"
    bare.mkdir()
    assert build_info.provenance_warning("image-sha", "worker-sha", cwd=bare) is None


def _count_subprocess_calls(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []
    real_run = subprocess.run

    def counting_run(*args, **kwargs):
        calls.append(args)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", counting_run)
    return calls


def test_worker_source_commit_is_cached_and_does_not_reinvoke_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """233a review #5: a long-lived process must not re-spawn git for every
    `_runner_image()` call asking the same question."""
    monkeypatch.delenv("GE_SOURCE_COMMIT", raising=False)
    repo, shas = _repo(tmp_path)
    build_info.clear_caches()
    calls = _count_subprocess_calls(monkeypatch)

    first = build_info.worker_source_commit(cwd=repo)
    calls_after_first = len(calls)
    second = build_info.worker_source_commit(cwd=repo)

    assert first == second == shas[-1]
    assert calls_after_first > 0
    assert len(calls) == calls_after_first


def test_is_ancestor_is_cached_and_does_not_reinvoke_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, shas = _repo(tmp_path, commits=2)
    build_info.clear_caches()
    calls = _count_subprocess_calls(monkeypatch)

    first = build_info.is_ancestor(shas[0], shas[1], cwd=repo)
    calls_after_first = len(calls)
    second = build_info.is_ancestor(shas[0], shas[1], cwd=repo)

    assert first is second is True
    assert calls_after_first > 0
    assert len(calls) == calls_after_first


def test_validate_commit_accepts_a_plausible_hex_sha() -> None:
    assert build_info.validate_commit("abc1234") == "abc1234"
    assert build_info.validate_commit("A" * 40) == "a" * 40  # normalized lowercase


def test_validate_commit_rejects_an_int() -> None:
    """233a review round 3 #2: a non-string label must never reach git."""
    assert build_info.validate_commit(12345670) is None


def test_validate_commit_rejects_a_list() -> None:
    assert build_info.validate_commit(["abc1234"]) is None


def test_validate_commit_rejects_a_nul_containing_string() -> None:
    assert build_info.validate_commit("abc123\x00") is None


def test_validate_commit_rejects_too_short_or_non_hex() -> None:
    assert build_info.validate_commit("abc12") is None  # 5 chars, below 7
    assert build_info.validate_commit("not-hex!") is None
    assert build_info.validate_commit(None) is None


def test_provenance_warning_treats_a_malformed_image_commit_as_unreadable() -> None:
    """233a review round 3 #2: validated in provenance_warning itself, so
    no unvalidated value reaches is_ancestor's git call from any caller."""
    assert build_info.provenance_warning(["not", "a", "string"], "abc1234") is None  # type: ignore[arg-type]
    assert build_info.provenance_warning(12345, "abc1234") is None  # type: ignore[arg-type]
    assert build_info.provenance_warning("abc123\x00", "abc1234") is None
