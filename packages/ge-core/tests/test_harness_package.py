"""Portable harness package safety and identity."""

import io
import tarfile

import pytest

from ge_core.harness_package import manifest, pack, safe_path, unpack


def test_package_round_trip_is_deterministic():
    """Both upload paths preserve source bytes and yield the same archive."""
    files = {
        "main.py": b"print('hello')\n",
        "ge.toml": b'[harness]\nname="hello"\nentrypoint="main:Harness"\n',
    }
    archive = pack(files)
    assert pack(dict(reversed(list(files.items())))) == archive
    assert unpack(archive) == files
    assert manifest(files).entrypoint == "main:Harness"


@pytest.mark.parametrize(
    "path",
    [
        "../escape",
        "/escape",
        "a/../escape",
        "a//b",
        "a\\b",
        ".git/config",
        "a/.git/config",
        "",
    ],
)
def test_unsafe_paths_are_rejected(path):
    """No archive member may leave the destination or replace Git configuration."""
    with pytest.raises(ValueError):
        safe_path(path)


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_links_and_special_files_are_rejected(kind):
    """Only ordinary source files are admitted from archives."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        entry = tarfile.TarInfo("source.py")
        entry.type = kind
        entry.linkname = "/etc/passwd"
        archive.addfile(entry)
    with pytest.raises(ValueError, match="non-regular"):
        unpack(data.getvalue())


def test_manifest_checks_entrypoint_and_dependency_pins():
    """A file reference or a dependency range cannot masquerade as a runnable pin."""
    files = {"ge.toml": b'[harness]\nname="hello"\nentrypoint="missing:Harness"\n'}
    with pytest.raises(ValueError, match="absent"):
        manifest(files)
    files["missing.py"] = b""
    files["ge.toml"] += b'requirements="requirements.txt"\n'
    files["requirements.txt"] = b"httpx>=0.28\n"
    with pytest.raises(ValueError, match="exact"):
        manifest(files)
    files["requirements.txt"] = b"httpx==0.28.1\n"
    assert manifest(files).requirements == "requirements.txt"


def test_executable_mode_survives_source_round_trip():
    """A native executable remains executable after upload and pull."""
    from ge_core.harness_package import SourceFiles

    files = SourceFiles()
    files["run.sh"] = b"#!/bin/sh\necho hello\n"
    files.executables.add("run.sh")
    archive = pack(files)
    restored = unpack(archive)
    assert restored.executables == {"run.sh"}
    assert pack(restored) == archive
    assert pack(dict(files)) != archive


def test_source_scan_refuses_platform_keys():
    """Uploaded source cannot embed a GE API credential."""
    from ge_core.harness_package import scan_source

    with pytest.raises(ValueError, match="credentials"):
        scan_source({"main.py": b'KEY="ge-sk-' + b"a" * 48 + b'"'})
