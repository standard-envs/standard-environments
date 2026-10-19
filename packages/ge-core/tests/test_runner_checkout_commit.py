"""The checkout root and source commit are read from `.git`, not from a git process."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_core import runner_contract
from ge_core.runner_contract import (
    CheckoutSourceUnavailable,
    describe_export_failure,
    repo_root,
    source_commit,
)
from ge_core.runner_images import build_request


def _git(cwd: Path, *args: str) -> str:
    """Run real git in `cwd` and return stdout."""
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        env=clean_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _fresh_caches():
    """Each test resolves from scratch."""
    runner_contract._checkout_root.cache_clear()
    yield
    runner_contract._checkout_root.cache_clear()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with one commit on a branch."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "a.txt").write_text("a")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "one")
    return root


@pytest.fixture
def no_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any git subprocess abort the way it did on the Mac."""

    def abort(*args, **kwargs):
        """A git that dies with SIGABRT."""
        return subprocess.CompletedProcess(args[0], -6, "", "abort trap")

    fake = SimpleNamespace(
        run=abort,
        SubprocessError=subprocess.SubprocessError,
        CompletedProcess=subprocess.CompletedProcess,
    )
    monkeypatch.setattr(runner_contract, "subprocess", fake)


def test_commit_equals_git_rev_parse_for_a_healthy_checkout(repo: Path) -> None:
    """The value is unchanged: what `git rev-parse HEAD` prints."""
    assert source_commit(repo) == _git(repo, "rev-parse", "HEAD")


def test_commit_resolves_with_git_aborting(repo: Path, no_git: None) -> None:
    """A crashing git no longer matters while `.git` is readable."""
    assert source_commit(repo) == _git(repo, "rev-parse", "HEAD")
    assert repo_root(repo / "sub") == repo


def test_commit_in_a_worktree(repo: Path, tmp_path: Path, no_git: None) -> None:
    """A worktree's `.git` file points at a gitdir whose refs live in the common dir."""
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "feature", str(worktree))
    (worktree / "b.txt").write_text("b")
    _git(worktree, "add", ".")
    _git(worktree, "commit", "-q", "-m", "two")

    assert source_commit(worktree) == _git(worktree, "rev-parse", "HEAD")
    assert source_commit(worktree) != source_commit(repo)


def test_commit_from_packed_refs(repo: Path, no_git: None) -> None:
    """A ref that only exists in packed-refs still resolves."""
    expected = _git(repo, "rev-parse", "HEAD")
    _git(repo, "pack-refs", "--all", "--prune")
    assert not (repo / ".git/refs/heads/main").exists()

    assert source_commit(repo) == expected


def test_commit_on_a_detached_head(repo: Path, no_git: None) -> None:
    """A detached HEAD holds the commit itself."""
    expected = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "--detach")

    assert source_commit(repo) == expected


def test_commit_reads_the_branch_as_it_is_now(repo: Path) -> None:
    """Only the worker snapshot keeps a commit; this reader follows the branch."""
    first = source_commit(repo)
    (repo / "b.txt").write_text("b")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "two")

    assert source_commit(repo) != first
    assert source_commit(repo) == _git(repo, "rev-parse", "HEAD")


def test_files_this_reader_cannot_interpret_fall_back_to_git(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the files are not readable here, git itself still resolves the commit."""
    monkeypatch.setattr(runner_contract, "_commit_from_git_dir", lambda root: None)

    assert source_commit(repo) == _git(repo, "rev-parse", "HEAD")


def test_a_git_failure_with_a_checkout_names_its_real_cause(
    repo: Path, no_git: None
) -> None:
    """When `.git` exists but nothing resolves, the error carries signal and stderr."""
    (repo / ".git/HEAD").write_text("garbage\n")

    with pytest.raises(CheckoutSourceUnavailable) as caught:
        source_commit(repo)

    message = str(caught.value)
    assert "signal 6" in message and "abort trap" in message
    assert "rev-parse" in message


def test_no_git_directory_is_not_a_checkout(tmp_path: Path) -> None:
    """A deployed install with no `.git` is still `None`, with no git run."""
    assert repo_root(tmp_path) is None


def test_build_request_uses_the_checkout_commit_when_git_aborts(
    repo: Path, no_git: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """build_request no longer shells out to git on every admit."""
    monkeypatch.delenv("GE_RUNNER_METADATA", raising=False)
    monkeypatch.setattr("ge_core.runner_images.repo_root", lambda: repo)
    monkeypatch.setattr(runner_contract, "runner_contract_digest", lambda: "c" * 16)
    monkeypatch.setattr(
        "ge_core.runner_images.worker_runner_contract_digest", lambda: "c" * 16
    )
    monkeypatch.setattr(
        "ge_core.runner_publications.public_key", lambda: object(), raising=False
    )
    monkeypatch.setattr(
        "ge_core.runner_publications.publication_authority",
        lambda key: "a" * 64,
        raising=False,
    )

    request = build_request("gcpbatch", "registry.test/ge/runner:old")

    assert request.source_commit == source_commit(repo)


def test_build_request_keeps_the_commit_its_contract_was_read_with(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pull under a running worker cannot pair an old commit with a new toolchain."""
    monkeypatch.delenv("GE_RUNNER_METADATA", raising=False)
    monkeypatch.delenv("GE_RUNNER_CONTRACT", raising=False)
    monkeypatch.setattr("ge_core.runner_images.repo_root", lambda: repo)
    monkeypatch.setattr(runner_contract, "repo_root", lambda cwd=None: repo)
    toolchain = {"bootstrap": "1" * 16}
    monkeypatch.setattr(
        runner_contract, "bootstrap_ingredient", lambda: toolchain["bootstrap"]
    )
    monkeypatch.setattr(runner_contract, "requirements_ingredient", lambda: "2" * 16)
    monkeypatch.setattr(runner_contract, "harbor_commit_ingredient", lambda: "3" * 40)
    monkeypatch.setattr(runner_contract, "recipe_ingredient", lambda: "4" * 16)
    monkeypatch.setattr(
        "ge_core.runner_publications.public_key", lambda: object(), raising=False
    )
    monkeypatch.setattr(
        "ge_core.runner_publications.publication_authority",
        lambda key: "a" * 64,
        raising=False,
    )
    first = build_request("gcpbatch", "registry.test/ge/runner:old")

    (repo / "a.txt").write_text("pulled")
    _git(repo, "commit", "-qam", "two")
    toolchain["bootstrap"] = "5" * 16
    second = build_request("gcpbatch", "registry.test/ge/runner:old")

    assert (second.source_commit, second.contract) == (
        first.source_commit,
        first.contract,
    )


def test_build_request_reads_commit_and_contract_in_one_call(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A contract that becomes readable after a pull is sent with the post-pull
    commit, because one call returns both."""
    monkeypatch.delenv("GE_RUNNER_METADATA", raising=False)
    monkeypatch.delenv("GE_RUNNER_CONTRACT", raising=False)
    monkeypatch.setattr("ge_core.runner_images.repo_root", lambda: repo)
    monkeypatch.setattr(runner_contract, "repo_root", lambda cwd=None: repo)

    def unavailable() -> str:
        """The lock export failing, as `uv export` does when it cannot run."""
        raise OSError("uv export failed")

    monkeypatch.setattr("ge_core.runner_images._requirements_ingredient", unavailable)
    reads = {"count": 0}

    def contract_after_pull() -> str | None:
        """Unreadable on the first read, which a pull follows; readable after."""
        reads["count"] += 1
        if reads["count"] == 1:
            (repo / "a.txt").write_text("pulled")
            _git(repo, "commit", "-qam", "two")
            return None
        return "6" * 16

    monkeypatch.setattr(runner_contract, "runner_contract_digest", contract_after_pull)
    monkeypatch.setattr(
        "ge_core.runner_publications.public_key", lambda: object(), raising=False
    )
    monkeypatch.setattr(
        "ge_core.runner_publications.publication_authority",
        lambda key: "a" * 64,
        raising=False,
    )

    request = build_request("gcpbatch", "registry.test/ge/runner:old")

    assert request.source_commit == _git(repo, "rev-parse", "HEAD")
    assert request.contract == "6" * 16


def test_snapshot_rereads_a_contract_when_a_pull_lands_during_the_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pull while the contract is being read moves the commit too, never one half."""
    monkeypatch.setattr(runner_contract, "repo_root", lambda cwd=None: repo)
    reads = {"count": 0}

    def contract_with_a_pull_midway() -> str:
        """The first read is interrupted by a pull; the second sees the new tree."""
        reads["count"] += 1
        if reads["count"] == 1:
            (repo / "a.txt").write_text("pulled")
            _git(repo, "commit", "-qam", "two")
            return "7" * 16
        return "8" * 16

    monkeypatch.setattr(
        runner_contract, "runner_contract_digest", contract_with_a_pull_midway
    )

    assert runner_contract.checkout_snapshot(repo) == (
        _git(repo, "rev-parse", "HEAD"),
        "8" * 16,
    )


def test_hosted_metadata_still_wins_over_the_checkout(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hosted path (`GE_RUNNER_METADATA`) is unchanged."""
    metadata = tmp_path / "meta.json"
    metadata.write_text(
        '{"contract": "' + "c" * 16 + '", "source_commit": "' + "d" * 40 + '"}'
    )
    monkeypatch.setenv("GE_RUNNER_METADATA", str(metadata))
    monkeypatch.setattr("ge_core.runner_images.repo_root", lambda: repo)
    monkeypatch.setattr(
        "ge_core.runner_images.worker_runner_contract_digest", lambda: "c" * 16
    )
    monkeypatch.setattr(
        "ge_core.runner_publications.public_key", lambda: object(), raising=False
    )
    monkeypatch.setattr(
        "ge_core.runner_publications.publication_authority",
        lambda key: "a" * 64,
        raising=False,
    )

    assert (
        build_request("gcpbatch", "registry.test/ge/runner:old").source_commit
        == "d" * 40
    )


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected"),
    [
        (128, "", "fatal: bad object HEAD", "exit code 128"),
        (0, "not-a-commit", "", "rev-parse"),
    ],
)
def test_git_failures_name_status_and_stderr(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    stdout: str,
    stderr: str,
    expected: str,
) -> None:
    """A non-zero exit or unusable output is reported with what git said."""
    monkeypatch.setattr(runner_contract, "_commit_from_git_dir", lambda root: None)
    fake = SimpleNamespace(
        run=lambda *a, **k: subprocess.CompletedProcess(
            a[0], returncode, stdout, stderr
        ),
        SubprocessError=subprocess.SubprocessError,
    )
    monkeypatch.setattr(runner_contract, "subprocess", fake)

    with pytest.raises(CheckoutSourceUnavailable) as caught:
        source_commit(repo)

    assert expected in str(caught.value)
    assert stderr in str(caught.value)


def test_git_missing_is_reported_not_hidden(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No git executable surfaces as an unavailable source, naming the command."""
    monkeypatch.setattr(runner_contract, "_commit_from_git_dir", lambda root: None)

    def missing(*args, **kwargs):
        """Pretend the executable does not exist."""
        raise FileNotFoundError("git")

    fake = SimpleNamespace(run=missing, SubprocessError=subprocess.SubprocessError)
    monkeypatch.setattr(runner_contract, "subprocess", fake)

    with pytest.raises(CheckoutSourceUnavailable, match="rev-parse"):
        source_commit(repo)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (FileNotFoundError(2, "No such file", "uv"), "uv not found on PATH"),
        (
            subprocess.CalledProcessError(2, ["uv", "export"], stderr="boom"),
            "exit code 2",
        ),
        (
            subprocess.CalledProcessError(-6, ["uv", "export"], stderr="boom"),
            "signal 6",
        ),
    ],
)
def test_export_failures_are_described(exc: BaseException, expected: str) -> None:
    """A uv failure is named, with status or signal and stderr."""
    assert expected in describe_export_failure(exc)


def test_build_request_names_a_failed_requirements_export(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a checkout and no contract, the error carries uv's real cause."""
    from ge_core import runner_images
    from ge_core.runner_publications import RunnerPublicationConfigurationError

    def failing():
        """uv is not installed."""
        raise FileNotFoundError(2, "No such file", "uv")

    monkeypatch.delenv("GE_RUNNER_METADATA", raising=False)
    monkeypatch.setattr(runner_images, "repo_root", lambda: repo)
    monkeypatch.setattr(runner_contract, "runner_contract_digest", lambda: None)
    monkeypatch.setattr(runner_images, "_requirements_ingredient", failing)

    with pytest.raises(
        RunnerPublicationConfigurationError, match="uv not found on PATH"
    ):
        build_request("gcpbatch", "registry.test/ge/runner:old")


def test_undecodable_packed_refs_fall_back_to_git(repo: Path) -> None:
    """A non-UTF-8 ref name in packed-refs must not turn into a permanent failure."""
    expected = _git(repo, "rev-parse", "HEAD")
    _git(repo, "pack-refs", "--all", "--prune")
    packed = repo / ".git/packed-refs"
    packed.write_bytes(packed.read_bytes() + expected.encode() + b" refs/heads/\xff\n")

    assert source_commit(repo) == expected


def test_a_head_naming_a_file_outside_refs_is_not_followed(repo: Path) -> None:
    """`ref: ORIG_HEAD` and friends are metadata, not refs."""
    expected = _git(repo, "rev-parse", "HEAD")
    (repo / ".git/ORIG_HEAD").write_text("b" * 40 + "\n")
    (repo / ".git/HEAD").write_text("ref: ORIG_HEAD\n")

    assert runner_contract._commit_from_git_dir(repo) is None
    assert expected


def test_an_unreadable_loose_ref_does_not_fall_through_to_packed_refs(
    repo: Path,
) -> None:
    """Only a missing loose ref may use packed-refs; other errors fall back to git."""
    branch = repo / ".git/refs/heads/main"
    packed_old = "c" * 40
    (repo / ".git/packed-refs").write_text(f"{packed_old} refs/heads/main\n")
    branch.unlink()
    branch.mkdir()  # reading a directory raises IsADirectoryError, not ENOENT

    with pytest.raises(OSError):
        runner_contract._commit_from_git_dir(repo)


def test_a_gitfile_without_the_space_is_not_trusted(repo: Path, tmp_path: Path) -> None:
    """git rejects `gitdir:` without a space, so the reader does too."""
    worktree = tmp_path / "bad"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir:{repo / '.git'}\n")

    assert runner_contract._commit_from_git_dir(worktree) is None


def test_the_git_fallback_ignores_an_inherited_git_dir(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GIT_DIR set by a hook must not make git answer for another repository."""
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    (other / "x").write_text("x")
    _git(other, "add", ".")
    _git(other, "commit", "-q", "-m", "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setattr(runner_contract, "_commit_from_git_dir", lambda root: None)

    assert source_commit(repo) == _git(repo, "rev-parse", "HEAD")


def test_a_worktree_ref_comes_from_the_common_dir_only(
    repo: Path, tmp_path: Path
) -> None:
    """A stray refs/heads file in the worktree's own git dir cannot win."""
    worktree = tmp_path / "wt2"
    _git(repo, "worktree", "add", "-q", "-b", "feat", str(worktree))
    expected = _git(worktree, "rev-parse", "HEAD")
    stray = repo / ".git/worktrees/wt2/refs/heads"
    stray.mkdir(parents=True)
    (stray / "feat").write_text("e" * 40 + "\n")

    assert source_commit(worktree) == expected


def test_an_incomplete_nested_git_directory_is_skipped(repo: Path) -> None:
    """An empty `.git` below a real checkout does not hide the outer repository."""
    inner = repo / "inner"
    (inner / ".git").mkdir(parents=True)

    assert repo_root(inner) == repo


def test_a_linked_worktree_with_a_broken_commondir_is_not_trusted(
    repo: Path, tmp_path: Path
) -> None:
    """A commondir pointing nowhere leaves the decision to git."""
    worktree = tmp_path / "wt3"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree))
    (repo / ".git/worktrees/wt3/commondir").write_text("/nonexistent/common\n")

    assert runner_contract._commit_from_git_dir(worktree) is None


def test_a_broken_gitfile_is_the_checkout_not_its_parent(
    repo: Path, tmp_path: Path
) -> None:
    """A nested checkout with an unreadable gitfile stops the search there."""
    inner = repo / "inner"
    inner.mkdir()
    (inner / ".git").write_text("gitdir: /nonexistent/gitdir\n")

    assert repo_root(inner) == inner
