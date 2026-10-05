"""The checkout root and source commit are read from `.git`, not from a git process."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_core import runner_contract
from ge_core.runner_contract import (
    CheckoutSourceUnavailable,
    RequirementsUnavailable,
    repo_root,
    requirements_ingredient,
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
    source_commit.cache_clear()
    runner_contract._checkout_root.cache_clear()
    yield
    source_commit.cache_clear()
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


def test_commit_is_resolved_once_per_process(repo: Path) -> None:
    """A second call is served from the cache even after the branch moves."""
    first = source_commit(repo)
    (repo / "b.txt").write_text("b")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "two")

    assert source_commit(repo) == first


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


def test_hosted_metadata_still_wins_over_the_checkout(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hosted path (`GE_RUNNER_METADATA`) is unchanged."""
    metadata = tmp_path / "meta.json"
    metadata.write_text('{"contract": "abc", "source_commit": "' + "d" * 40 + '"}')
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


@pytest.fixture
def requirements_checkout(repo: Path, monkeypatch: pytest.MonkeyPatch):
    """A checkout whose requirements export is controlled by the test."""
    requirements_ingredient.cache_clear()
    monkeypatch.setattr("ge_core.runner_contract.repo_root", lambda cwd=None: repo)
    yield repo
    requirements_ingredient.cache_clear()


def test_requirements_digest_is_unchanged_for_a_healthy_export(
    requirements_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The value is exactly requirements_digest of the export."""
    from ge_core import runner_code

    export = "foo==1 \\\n    --hash=sha256:abc\n"
    monkeypatch.setattr(runner_code, "export_requirements", lambda root: export)

    assert requirements_ingredient() == runner_code.requirements_digest(export)


def test_a_missing_uv_says_so(
    requirements_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No uv executable is named as such, not reported as missing metadata."""
    from ge_core import runner_code

    def missing(root):
        """uv is not on PATH."""
        raise FileNotFoundError("uv")

    monkeypatch.setattr(runner_code, "export_requirements", missing)

    with pytest.raises(RequirementsUnavailable, match="uv not found on PATH"):
        requirements_ingredient()


@pytest.mark.parametrize(
    ("returncode", "expected"), [(2, "exit code 2"), (-6, "signal 6")]
)
def test_a_failed_export_names_the_command_status_and_stderr(
    requirements_checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    expected: str,
) -> None:
    """A uv failure carries its command, exit code or signal, and stderr."""
    from ge_core import runner_code

    def fail(root):
        """uv ends badly."""
        raise subprocess.CalledProcessError(
            returncode, ["uv", "export"], stderr="resolution failed"
        )

    monkeypatch.setattr(runner_code, "export_requirements", fail)

    with pytest.raises(RequirementsUnavailable) as caught:
        requirements_ingredient()

    message = str(caught.value)
    assert "uv" in message and expected in message and "resolution failed" in message


def test_a_failure_is_not_cached_but_a_success_is(
    requirements_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One failed export must not poison the process; the next call retries."""
    from ge_core import runner_code

    calls = {"n": 0}

    def flaky(root):
        """Fail once, then succeed."""
        calls["n"] += 1
        if calls["n"] == 1:
            raise FileNotFoundError("uv")
        return "foo==1\n"

    monkeypatch.setattr(runner_code, "export_requirements", flaky)

    with pytest.raises(RequirementsUnavailable):
        requirements_ingredient()
    first = requirements_ingredient()
    assert first is not None and requirements_ingredient() == first
    assert calls["n"] == 2


def test_no_checkout_still_means_no_requirements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployed install with no checkout returns None and runs nothing."""
    requirements_ingredient.cache_clear()
    monkeypatch.setattr("ge_core.runner_contract.repo_root", lambda cwd=None: None)

    assert requirements_ingredient() is None
    requirements_ingredient.cache_clear()


async def test_publication_lookup_stays_lenient_when_requirements_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lookup that never builds finds nothing, as it did before the named error."""
    from ge_core import runner_images

    def broken():
        """The worker's contract cannot be computed."""
        raise RequirementsUnavailable("uv not found on PATH")

    monkeypatch.setattr(runner_images, "worker_runner_contract_digest", broken)

    assert (
        await runner_images.compatible_publication(
            object(), "registry.test/ge/runner:old", "gcpbatch"
        )
        is None
    )


def test_an_absolute_ref_in_head_is_never_followed(repo: Path, tmp_path: Path) -> None:
    """HEAD naming an absolute path is refused, not read, and git has the last word."""
    outside = tmp_path / "outside"
    outside.write_text("a" * 40 + "\n")
    (repo / ".git/HEAD").write_text(f"ref: {outside}\n")

    assert runner_contract._commit_from_git_dir(repo) is None
