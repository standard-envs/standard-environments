"""Reject provenance drift and accidental context expansion before image builds."""

import base64
import hashlib
import io
import json
import tarfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.trace_studio_spike import prepare_image


def tar_bytes(name: str, content: bytes, *, symlink: bool = False) -> bytes:
    """Create one archive member for hash and file-type checks."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        member = tarfile.TarInfo(name)
        member.size = len(content)
        if symlink:
            member.type = tarfile.SYMTYPE
            member.linkname = "/etc/passwd"
        archive.addfile(member, io.BytesIO(content))
    return stream.getvalue()


def test_archive_rejects_replaced_asset() -> None:
    """An official-looking archive cannot replace an independently pinned asset."""
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        prepare_image.archive_files(tar_bytes("asset", b"changed"), {"asset": "0" * 64})


def test_archive_rejects_symlink() -> None:
    """Archive extraction never follows an asset symlink."""
    with pytest.raises(ValueError, match="regular archive member"):
        prepare_image.archive_files(
            tar_bytes("asset", b"", symlink=True), {"asset": ""}
        )


def test_checked_bytes_rejects_symlink_and_hardlink(tmp_path: Path) -> None:
    """Mutable aliases never qualify as trusted input files."""
    path = tmp_path / "asset"
    path.write_bytes(b"original")
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    with pytest.raises(ValueError, match="independent regular file"):
        prepare_image.checked_bytes(alias)
    alias.unlink()
    alias.hardlink_to(path)
    with pytest.raises(ValueError, match="independent regular file"):
        prepare_image.checked_bytes(path)


def test_context_rejects_scratch_even_with_valid_source(tmp_path: Path) -> None:
    """Unexpected scratch or secrets refuse the context before package install."""
    (tmp_path / "provenance").mkdir()
    (tmp_path / "asset").write_bytes(b"trusted")
    (tmp_path / "provenance/context.json").write_text(
        json.dumps({"files": {"asset": hashlib.sha256(b"trusted").hexdigest()}})
    )
    prepare_image.verify_context(tmp_path)
    (tmp_path / ".env").write_text("unexpected")
    with pytest.raises(ValueError, match="unexpected files"):
        prepare_image.verify_context(tmp_path)
    (tmp_path / ".env").unlink()
    (tmp_path / "scratch").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="unexpected files"):
        prepare_image.verify_context(tmp_path)


def test_base_dependency_drift_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """The immutable base must actually contain the recorded GE package pins."""
    monkeypatch.setattr(
        prepare_image.importlib.metadata, "version", Mock(return_value="0")
    )
    with pytest.raises(ValueError, match="fastapi==0.163.2"):
        prepare_image.verify_base({"base": {"python_packages": {"fastapi": "0.163.2"}}})


def test_installed_debian_dependency_drift_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resolved transitive library cannot silently replace the exact package pin."""
    monkeypatch.setattr(
        prepare_image.subprocess, "check_output", Mock(return_value="0")
    )
    with pytest.raises(ValueError, match="installed Debian package differs: tmux"):
        prepare_image.verify_installed(
            {
                "base": {"python_packages": {}},
                "debian": {"packages": [{"name": "tmux", "version": "3.5a-3"}]},
            }
        )


def test_preparation_copies_only_verified_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage verified source and assets without repository secrets or scratch."""
    repo = tmp_path / "repo"
    spike = repo / prepare_image.SPIKE
    spike.mkdir(parents=True)
    (repo / ".env").write_text("never copy")
    (spike / "scratch.log").write_text("never copy")
    (spike / "relay.py").write_bytes(b"trusted relay")
    (spike / "Dockerfile.phase2").write_bytes(b"FROM pinned")
    tts = tar_bytes("plugin/src/trace_to_skill/example.py", b"trusted tts")
    xterm = tar_bytes("package/lib/xterm.js", b"trusted xterm")
    tarball = tmp_path / "xterm.tgz"
    tarball.write_bytes(xterm)
    manifest = {
        "tts": {
            "prefix": "plugin/",
            "commit": "commit",
            "archive_sha256": hashlib.sha256(tts).hexdigest(),
            "files": {
                "src/trace_to_skill/example.py": hashlib.sha256(
                    b"trusted tts"
                ).hexdigest()
            },
        },
        "xterm": {
            "sha256": hashlib.sha256(xterm).hexdigest(),
            "integrity": "sha512-"
            + base64.b64encode(hashlib.sha512(xterm).digest()).decode(),
            "files": {
                "package/lib/xterm.js": hashlib.sha256(b"trusted xterm").hexdigest()
            },
        },
        "debian": {"packages": []},
    }
    (spike / "phase2-assets.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(
        prepare_image, "SOURCE_FILES", ("relay.py", "phase2-assets.json")
    )
    monkeypatch.setattr(prepare_image.subprocess, "run", Mock())
    monkeypatch.setattr(
        prepare_image.subprocess,
        "check_output",
        Mock(side_effect=["source-commit\n", tts]),
    )
    output = tmp_path / "context"
    prepare_image.prepare_context(repo, tmp_path, tarball, tmp_path, output)
    prepare_image.verify_context(output)
    assert {
        str(path.relative_to(output)) for path in output.rglob("*") if path.is_file()
    } == {
        "source/scripts/trace_studio_spike/relay.py",
        "source/scripts/trace_studio_spike/phase2-assets.json",
        "Dockerfile.phase2",
        "tts/src/trace_to_skill/example.py",
        "assets/xterm.js",
        "provenance/context.json",
    }
    assert (output / "tts/src/trace_to_skill/example.py").read_bytes() == b"trusted tts"
    assert (output / "assets/xterm.js").read_bytes() == b"trusted xterm"
