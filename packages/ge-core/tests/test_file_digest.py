"""File digests stream in chunks and never read a whole file into memory."""

import hashlib
from pathlib import Path

from ge_core.file_digest import sha256_file


def test_sha256_file_streams_and_reports_size(tmp_path, monkeypatch):
    """A multi-chunk file hashes and sizes correctly without Path.read_bytes."""
    path = tmp_path / "large.bin"
    data = b"ge" * (1024 * 1024 + 7)
    path.write_bytes(data)

    def refuse(self):
        """Any whole read fails the test."""
        raise AssertionError("file read whole into memory")

    monkeypatch.setattr(Path, "read_bytes", refuse)
    assert sha256_file(path) == (hashlib.sha256(data).hexdigest(), len(data))
