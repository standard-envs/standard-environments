"""Keep hash-locked source downloads inside their destination tree."""

from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / "generator"))
import fetch_sources  # noqa: E402

DATA = b"# Locked upstream source\n"


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Return known upstream bytes without making a network request."""
    monkeypatch.setattr(fetch_sources, "urlopen", lambda *args, **kwargs: io.BytesIO(DATA))


def source_lock(tmp_path: Path, source_id: str = "source", name: str = "runtime.py") -> Path:
    """Write a source lock with a valid digest for the mocked response."""
    source = {
        "id": source_id,
        "repository": "https://github.com/a/b",
        "commit": "a" * 40,
        "files": {name: hashlib.sha256(DATA).hexdigest()},
    }
    lock = tmp_path / "lock.json"
    lock.write_text(json.dumps({"version": 1, "sources": [source]}))
    return lock


@pytest.mark.usefixtures("upstream")
@pytest.mark.parametrize("source_id", ["", ".", "..", "../outside", "nested/source", "nested\\source", "C:\\source"])
def test_fetch_rejects_unsafe_source_ids(tmp_path: Path, source_id: str) -> None:
    """Reject IDs that could replace the source directory or introduce path components."""
    runtime = tmp_path / "runtime.py"
    runtime.write_bytes(b"trusted runtime")
    with pytest.raises(ValueError, match="Unsafe source ID"):
        fetch_sources.fetch(source_lock(tmp_path, source_id), tmp_path / "sources")
    assert runtime.read_bytes() == b"trusted runtime"


@pytest.mark.usefixtures("upstream")
def test_fetch_rejects_absolute_source_id(tmp_path: Path) -> None:
    """Reject an absolute ID even when all selected file names are relative."""
    outside = tmp_path / "outside"
    with pytest.raises(ValueError, match="Unsafe source ID"):
        fetch_sources.fetch(source_lock(tmp_path, str(outside)), tmp_path / "sources")
    assert not outside.exists()


@pytest.mark.usefixtures("upstream")
@pytest.mark.parametrize("link_file", [False, True])
def test_fetch_rejects_symlink_escape(tmp_path: Path, link_file: bool) -> None:
    """Reject source directories and selected files that resolve outside the destination."""
    destination = tmp_path / "sources"
    destination.mkdir()
    runtime = tmp_path / "runtime.py"
    runtime.write_bytes(b"trusted runtime")
    if link_file:
        (destination / "source").mkdir()
        (destination / "source/runtime.py").symlink_to(runtime)
    else:
        (destination / "source").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="Unsafe source path"):
        fetch_sources.fetch(source_lock(tmp_path), destination)
    assert runtime.read_bytes() == b"trusted runtime"


@pytest.mark.usefixtures("upstream")
@pytest.mark.parametrize("name", ["../runtime.py", "nested/../../runtime.py"])
def test_fetch_rejects_parent_file_paths(tmp_path: Path, name: str) -> None:
    """Retain traversal rejection for upstream-relative file names."""
    with pytest.raises(ValueError, match="Unsafe source path"):
        fetch_sources.fetch(source_lock(tmp_path, name=name), tmp_path / "sources")


@pytest.mark.usefixtures("upstream")
def test_fetch_preserves_nested_files_and_notices(tmp_path: Path) -> None:
    """Preserve nested upstream paths and hash-check notice downloads."""
    lock = source_lock(tmp_path, "editorial-skills", "skills/copy/SKILL.md")
    content = json.loads(lock.read_text())
    content["sources"][0]["notices"] = {"LICENSE": hashlib.sha256(DATA).hexdigest()}
    lock.write_text(json.dumps(content))
    destination = tmp_path / "sources"
    fetch_sources.fetch(lock, destination)
    assert (destination / "editorial-skills/skills/copy/SKILL.md").read_bytes() == DATA
    assert (destination / "editorial-skills/LICENSE").read_bytes() == DATA


@pytest.mark.usefixtures("upstream")
def test_fetch_rejects_notice_hash_mismatch(tmp_path: Path) -> None:
    """Reject changed license bytes before writing the notice file."""
    lock = source_lock(tmp_path)
    content = json.loads(lock.read_text())
    content["sources"][0]["notices"] = {"LICENSE": "0" * 64}
    lock.write_text(json.dumps(content))
    destination = tmp_path / "sources"
    with pytest.raises(ValueError, match="Source digest mismatch: source/LICENSE"):
        fetch_sources.fetch(lock, destination)
    assert not (destination / "source/LICENSE").exists()
