"""Check trusted startup paths with synthetic filesystem boundaries."""

import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.trace_studio_spike import local


@pytest.mark.parametrize(
    "resolved",
    ["/cache/runs/current/assets/xterm.js", "/cache/runs/previous/assets/xterm.js"],
    ids=["current-run", "previous-run"],
)
def test_trusted_asset_rejects_canonical_run_path(
    monkeypatch: pytest.MonkeyPatch, resolved: str
) -> None:
    """Reject a direct path or symlink resolving into any writable run directory."""
    source = Path("/installed/xterm.js")
    monkeypatch.setattr(Path, "resolve", Mock(return_value=Path(resolved)))
    with pytest.raises(ValueError, match="outside"):
        local._trusted_path(source, Path("/cache/runs"))


def test_trusted_asset_returns_canonical_regular_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin a selected external asset to its resolved regular file."""
    monkeypatch.setattr(Path, "resolve", Mock(return_value=Path("/installed/xterm.js")))
    monkeypatch.setattr(Path, "is_file", Mock(return_value=True))
    monkeypatch.setattr(Path, "stat", Mock(return_value=SimpleNamespace(st_nlink=1)))
    assert local._trusted_path(Path("/alias/xterm.js"), Path("/cache/runs")) == Path(
        "/installed/xterm.js"
    )


def test_trusted_asset_requires_one_filesystem_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse external regular assets unless metadata records exactly one link."""
    monkeypatch.setattr(Path, "resolve", Mock(return_value=Path("/installed/xterm.js")))
    monkeypatch.setattr(Path, "is_file", Mock(return_value=True))
    monkeypatch.setattr(Path, "stat", Mock(return_value=SimpleNamespace(st_nlink=2)))
    with pytest.raises(ValueError, match="one filesystem link"):
        local._trusted_path(Path("/installed/xterm.js"), Path("/cache/runs"))


@pytest.mark.parametrize("links", [1, 2], ids=["single", "multiple"])
def test_trusted_tts_requires_one_link_for_regular_package_files(
    monkeypatch: pytest.MonkeyPatch, links: int
) -> None:
    """Check package files while accepting ordinary multi-link directories."""
    root = Path("/installed/tts")
    directory = root / "trace_to_skill/web"
    asset = directory / "app.js"
    monkeypatch.setattr(Path, "resolve", Mock(return_value=root))
    monkeypatch.setattr(Path, "is_dir", Mock(return_value=True))
    monkeypatch.setattr(Path, "is_symlink", Mock(return_value=False))
    monkeypatch.setattr(Path, "rglob", Mock(return_value=iter([directory, asset])))
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda path: SimpleNamespace(
            st_mode=stat.S_IFREG if path == asset else stat.S_IFDIR,
            st_nlink=links if path == asset else 2,
        ),
    )
    if links == 1:
        assert local._trusted_path(root, Path("/cache/runs"), package=True) == root
    else:
        with pytest.raises(ValueError, match="one filesystem link"):
            local._trusted_path(root, Path("/cache/runs"), package=True)


def test_trusted_tts_rejects_package_symlink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse a TTS package tree containing a symlink before importing it."""
    monkeypatch.setattr(Path, "resolve", Mock(return_value=Path("/installed/tts")))
    monkeypatch.setattr(Path, "is_dir", Mock(return_value=True))
    monkeypatch.setattr(Path, "rglob", Mock(return_value=iter([Path("/link")])))
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == Path("/link"))
    monkeypatch.setattr(
        Path, "lstat", Mock(return_value=SimpleNamespace(st_mode=stat.S_IFLNK))
    )
    with pytest.raises(ValueError, match="symlink"):
        local._trusted_path(Path("/installed/tts"), Path("/cache/runs"), package=True)


@pytest.mark.parametrize("package", [False, True], ids=["asset", "tts"])
def test_trusted_path_requires_installed_input(
    monkeypatch: pytest.MonkeyPatch, package: bool
) -> None:
    """Refuse a missing asset or a root without the installed TTS package."""
    monkeypatch.setattr(Path, "resolve", Mock(return_value=Path("/installed/input")))
    monkeypatch.setattr(Path, "is_file", Mock(return_value=False))
    monkeypatch.setattr(Path, "is_dir", Mock(return_value=False))
    with pytest.raises(ValueError, match="installed"):
        local._trusted_path(
            Path("/installed/input"), Path("/cache/runs"), package=package
        )


def test_metadata_grants_exact_selected_ancestors() -> None:
    """Grant metadata only on the deduplicated ancestors of selected inputs."""
    assert local._sandbox_metadata(
        (
            Path("/trusted/tts/src"),
            Path("/trusted/xterm/lib/xterm.js"),
            Path("/trusted/xterm/css/xterm.css"),
        )
    ) == (
        '(allow file-read-metadata (literal "/") (literal "/trusted") '
        '(literal "/trusted/tts") (literal "/trusted/xterm") '
        '(literal "/trusted/xterm/css") (literal "/trusted/xterm/lib"))'
    )


def test_metadata_quotes_spaces_quotes_and_backslashes() -> None:
    """Keep special path characters inside selected SBPL string literals."""
    assert local._sandbox_metadata(
        (Path('/trusted/with space/"quoted"/back\\slash/xterm.js'),)
    ) == (
        '(allow file-read-metadata (literal "/") (literal "/trusted") '
        '(literal "/trusted/with space") '
        r'(literal "/trusted/with space/\"quoted\"") '
        r'(literal "/trusted/with space/\"quoted\"/back\\slash"))'
    )


def test_profile_combines_trusted_policy_and_selected_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compose the immutable base policy with only selected ancestor metadata."""
    policy = Path("/worktree/scripts/trace_studio_spike/loopback.sb")
    reads: list[Path] = []

    def read_text(path: Path) -> str:
        """Mock only the profile-file read at the process boundary."""
        reads.append(path)
        return "(version 1)\n(deny file-link)\n"

    monkeypatch.setattr(Path, "read_text", read_text)
    assert local._sandbox_profile(
        policy, (Path("/trusted/tts/src"), Path("/trusted/xterm.js"))
    ) == (
        "(version 1)\n(deny file-link)\n\n"
        '(allow file-read-metadata (literal "/") (literal "/trusted") '
        '(literal "/trusted/tts"))'
    )
    assert reads == [policy]


def test_wrapper_uses_composed_selected_profile() -> None:
    """Pass the selected canonical inputs through the composed-profile seam."""
    wrapper = Path(local.__file__).with_name("run-isolated.sh").read_text()
    assert "from scripts.trace_studio_spike.local import _sandbox_profile" in wrapper
    assert (
        "print(_sandbox_profile(Path(sys.argv[1]), "
        "tuple(Path(value) for value in sys.argv[2:])))" in wrapper
    )
    assert (
        '\' "$workspace/scripts/trace_studio_spike/loopback.sb" '
        '"$tts_src" "$xterm_js" "$xterm_css")' in wrapper
    )
    assert '/usr/bin/sandbox-exec -p "$sandbox_profile"' in wrapper


def test_policy_explicitly_denies_file_link_after_writable_scratch() -> None:
    """Keep a defensive link deny after the scratch file-write allowance."""
    policy = Path(local.__file__).with_name("loopback.sb").read_text()
    assert "(deny file-link)" in policy.splitlines()
    assert policy.index("(deny file-link)") > policy.index("(allow file-write*")
