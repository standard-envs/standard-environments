"""Check trusted startup paths with synthetic filesystem boundaries."""

from pathlib import Path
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
    assert local._trusted_path(Path("/alias/xterm.js"), Path("/cache/runs")) == Path(
        "/installed/xterm.js"
    )


def test_trusted_tts_rejects_package_symlink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse a TTS package tree containing a symlink before importing it."""
    monkeypatch.setattr(Path, "resolve", Mock(return_value=Path("/installed/tts")))
    monkeypatch.setattr(Path, "is_dir", Mock(return_value=True))
    monkeypatch.setattr(Path, "rglob", Mock(return_value=iter([Path("/link")])))
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == Path("/link"))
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
