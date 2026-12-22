"""Exercise the optional private .hosted/ checkout and its Git boundary."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "hosted_checkout.py"


def _load():
    """Load the script module without changing the real checkout."""
    spec = importlib.util.spec_from_file_location("hosted_checkout", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    """Run git in *repo* without inherited Git local environment."""
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout


def _public_repo(path: Path, *, ignored: bool = True) -> Path:
    """Create a public checkout, with .hosted ignored when requested."""
    path.mkdir()
    _git(path, "init", "-q")
    (path / "README.md").write_text("public\n")
    if ignored:
        (path / ".gitignore").write_text("/.hosted/\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")
    return path


def _private_repo(path: Path) -> Path:
    """Create a private repository to clone into .hosted/."""
    path.mkdir()
    _git(path, "init", "-q")
    (path / "private.txt").write_text("private\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "private")
    return path


def test_checkout_clones_private_repo_into_ignored_hosted_dir_and_keeps_roots_separate(
    tmp_path: Path,
) -> None:
    """The nested clone is ignored by the outer checkout and keeps its own root."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private")
    hosted = public / ".hosted"

    roots = module.checkout_hosted(public, hosted, str(private))

    assert roots.public_root == public.resolve()
    assert roots.hosted_root == hosted.resolve()
    assert _git(public, "rev-parse", "--show-toplevel").strip() == str(public.resolve())
    assert _git(hosted, "rev-parse", "--show-toplevel").strip() == str(hosted.resolve())
    assert _git(public, "status", "--porcelain") == ""
    dry_run = _git(public, "add", "--all", "--dry-run")
    assert ".hosted" not in dry_run
    (hosted / "private.txt").write_text("changed\n")
    _git(hosted, "add", "-A")
    _git(hosted, "commit", "-qm", "private work")
    assert _git(public, "status", "--porcelain") == ""
    assert "private work" in _git(hosted, "log", "--oneline", "-1")


def test_checkout_refuses_a_target_the_public_checkout_does_not_ignore(
    tmp_path: Path,
) -> None:
    """Cloning into an untracked .hosted would pollute the public checkout."""
    module = _load()
    public = _public_repo(tmp_path / "public", ignored=False)
    private = _private_repo(tmp_path / "private")
    hosted = public / ".hosted"

    with pytest.raises(module.HostedCheckoutError, match="not ignored"):
        module.checkout_hosted(public, hosted, str(private))
    assert not hosted.exists()


def test_checkout_refuses_a_non_git_non_empty_hosted_directory(tmp_path: Path) -> None:
    """Existing private-looking files are never overwritten by a clone."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    hosted = public / ".hosted"
    hosted.mkdir()
    kept = hosted / "keep.txt"
    kept.write_text("keep\n")

    with pytest.raises(module.HostedCheckoutError, match="not a Git checkout"):
        module.checkout_hosted(public, hosted, str(tmp_path / "unused"))
    assert kept.read_text() == "keep\n"


def test_repeated_checkout_preserves_existing_hosted_checkout(tmp_path: Path) -> None:
    """Re-running setup leaves private branches and uncommitted work untouched."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private")
    hosted = public / ".hosted"
    module.checkout_hosted(public, hosted, str(private))
    (hosted / "private.txt").write_text("uncommitted private work\n")

    roots = module.checkout_hosted(public, hosted, str(private))

    assert roots.hosted_root == hosted.resolve()
    assert (hosted / "private.txt").read_text() == "uncommitted private work\n"


def test_repeated_checkout_refuses_a_different_repository_origin(
    tmp_path: Path,
) -> None:
    """An existing .hosted checkout must match the requested repository origin."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private")
    other = _private_repo(tmp_path / "other")
    hosted = public / ".hosted"
    module.checkout_hosted(public, hosted, str(private))

    with pytest.raises(module.HostedCheckoutError, match="origin"):
        module.checkout_hosted(public, hosted, str(other))


def test_repeated_checkout_refuses_existing_checkout_without_origin(
    tmp_path: Path,
) -> None:
    """An existing checkout with no origin remote cannot be accepted."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    hosted = public / ".hosted"
    hosted.mkdir()
    _git(hosted, "init", "-q")
    (hosted / "work.txt").write_text("work\n")

    with pytest.raises(module.HostedCheckoutError, match="origin"):
        module.checkout_hosted(public, hosted, str(tmp_path / "other"))


def test_repeated_checkout_accepts_equivalent_relative_repository_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The requested repository is normalized before comparing it with origin."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private")
    hosted = public / ".hosted"
    module.checkout_hosted(public, hosted, str(private))
    monkeypatch.chdir(tmp_path)

    roots = module.checkout_hosted(public, hosted, "private")

    assert roots.hosted_root == hosted.resolve()


def test_repeated_checkout_reads_raw_origin_with_insteadof_rewrite(
    tmp_path: Path,
) -> None:
    """An insteadOf rewrite of origin must not make the same repository mismatch."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private")
    hosted = public / ".hosted"
    module.checkout_hosted(public, hosted, str(private))
    url = "https://example.invalid/private.git"
    _git(hosted, "remote", "set-url", "origin", url)
    _git(hosted, "config", f"url.{private}.insteadOf", url)

    roots = module.checkout_hosted(public, hosted, url)

    assert roots.hosted_root == hosted.resolve()


def test_repeated_checkout_requires_a_local_origin_not_a_global_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A global remote.origin.url must not stand in for the checkout's own origin."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private")
    hosted = public / ".hosted"
    hosted.mkdir()
    _git(hosted, "init", "-q")
    (hosted / "work.txt").write_text("work\n")
    global_config = tmp_path / "gitconfig"
    global_config.write_text(f'[remote "origin"]\n\turl = {private}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))

    with pytest.raises(module.HostedCheckoutError, match="origin"):
        module.checkout_hosted(public, hosted, str(private))


def test_repeated_checkout_matches_file_url_origin_to_local_path(
    tmp_path: Path,
) -> None:
    """A file:// origin and the same local path, even ending .git, are equal."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private.git")
    hosted = public / ".hosted"
    module.checkout_hosted(public, hosted, str(private))
    _git(hosted, "remote", "set-url", "origin", private.as_uri())

    roots = module.checkout_hosted(public, hosted, str(private))

    assert roots.hosted_root == hosted.resolve()


def test_repeated_checkout_matches_local_path_origin_to_file_url(
    tmp_path: Path,
) -> None:
    """A local path origin equals the same repository requested as a file:// URL."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private.git")
    hosted = public / ".hosted"
    module.checkout_hosted(public, hosted, str(private))

    roots = module.checkout_hosted(public, hosted, private.as_uri())

    assert roots.hosted_root == hosted.resolve()


def test_repeated_checkout_matches_equivalent_remote_forms(tmp_path: Path) -> None:
    """URL scheme, user, .git suffix and trailing slash do not change identity."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private")
    hosted = public / ".hosted"
    module.checkout_hosted(public, hosted, str(private))
    _git(
        hosted,
        "remote",
        "set-url",
        "origin",
        "git@github.com:standard-envs/cloud.git",
    )

    roots = module.checkout_hosted(
        public, hosted, "https://github.com/standard-envs/cloud/"
    )

    assert roots.hosted_root == hosted.resolve()


def test_verify_refuses_a_hosted_directory_with_no_own_git_root(tmp_path: Path) -> None:
    """A plain directory inside the outer checkout is not a nested workspace."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    hosted = public / ".hosted"
    hosted.mkdir()
    (hosted / "file.txt").write_text("x\n")

    with pytest.raises(module.HostedCheckoutError, match="not its own Git root"):
        module.verify_hosted_checkout(public, hosted)


def test_cli_reports_both_roots_and_errors_on_missing_hosted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The CLI exposes checkout and verify and fails cleanly before setup."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private")
    monkeypatch.setattr(module, "_repo_root", lambda: public)

    assert module.main(["verify"]) == 1
    assert "error:" in capsys.readouterr().err
    assert module.main(["checkout", "--repository", str(private)]) == 0
    output = capsys.readouterr().out
    assert str(public.resolve()) in output
    assert str((public / ".hosted").resolve()) in output
    assert module.main(["verify"]) == 0


def test_cli_resolves_relative_hosted_dir_and_repository_from_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relative CLI paths work from any cwd instead of hopping git's cwd."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    _private_repo(tmp_path / "private")
    monkeypatch.setattr(module, "_repo_root", lambda: public)
    monkeypatch.chdir(tmp_path)

    assert (
        module.main(
            ["--hosted-dir", "public/.hosted", "checkout", "--repository", "private"]
        )
        == 0
    )
    assert (public / ".hosted" / "private.txt").read_text() == "private\n"


def test_checkout_ignores_inherited_git_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook's GIT_DIR cannot redirect checkout or verification into another repo."""
    module = _load()
    other = _public_repo(tmp_path / "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    public = _public_repo(tmp_path / "public")
    private = _private_repo(tmp_path / "private")

    roots = module.checkout_hosted(public, public / ".hosted", str(private))

    assert roots.hosted_root == (public / ".hosted").resolve()
    assert _git(public, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/standard-envs/cloud.git",
        "ssh://git@github.com/standard-envs/cloud.git",
        "git@github.com:standard-envs/cloud.git",
        "github.com:standard-envs/cloud.git",
    ],
)
def test_resolve_repository_keeps_remote_addresses(remote: str) -> None:
    """URL and scp-style remotes are not rewritten as local paths."""
    module = _load()

    assert module._resolve_repository(remote) == remote


def test_resolve_repository_expands_a_home_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expanded ~/... path is returned expanded, never as a literal tilde."""
    module = _load()
    monkeypatch.setenv("HOME", str(tmp_path))

    assert module._resolve_repository("~/cloud.git") == str(tmp_path / "cloud.git")


def test_cli_rejects_a_symlinked_hosted_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A .hosted symlink to another ignored directory cannot bypass the guard."""
    module = _load()
    public = _public_repo(tmp_path / "public")
    target = _private_repo(public / "ignored-target")
    (public / ".gitignore").write_text("/.hosted/\n/ignored-target/\n")
    (public / ".hosted").symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(module, "_repo_root", lambda: public)

    assert module.main(["verify"]) == 1
    assert "symlink" in capsys.readouterr().err
    assert module.main(["--hosted-dir", str(public / ".hosted"), "verify"]) == 1
    assert "symlink" in capsys.readouterr().err
    assert module.main(["checkout", "--repository", str(tmp_path / "unused")]) == 1
    assert "symlink" in capsys.readouterr().err
