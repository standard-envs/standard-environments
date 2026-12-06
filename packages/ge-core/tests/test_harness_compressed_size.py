"""Compressed source archives are not refused by the retired size cap."""

from ge_core import harness_package


def test_pack_has_no_compressed_size_refusal(monkeypatch):
    """Packing does not reject an archive at the old compressed-size check."""
    monkeypatch.setattr(harness_package, "MAX_ARCHIVE", 8, raising=False)
    archive = harness_package.pack({"file.txt": b"content"})
    assert len(archive) > 8
    assert harness_package.unpack(archive) == {"file.txt": b"content"}


def test_unpack_has_no_compressed_size_refusal(monkeypatch):
    """Unpacking accepts a valid archive larger than the former threshold."""
    archive = harness_package.pack({"file.txt": b"content"})
    monkeypatch.setattr(harness_package, "MAX_ARCHIVE", 8, raising=False)
    assert harness_package.unpack(archive) == {"file.txt": b"content"}


def test_source_archive_has_no_compressed_size_refusal(monkeypatch):
    """Streaming readers accept a valid archive beyond the old threshold."""
    archive = harness_package.pack({"file.txt": b"content"})
    monkeypatch.setattr(harness_package, "MAX_ARCHIVE", 8, raising=False)
    with harness_package.source_archive(archive) as source:
        assert [member.name for member in source] == ["file.txt"]
