"""The shared credential checks: a scan fed in pieces answers as a whole-file scan,
and an archive on a seekable handle is read in place."""

from __future__ import annotations

import io
import tarfile

import pytest

from ge_core import secret_scan
from ge_core.secret_scan import LeakScan, platform_key, scan_archive_file

TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8" * 2
PLATFORM = platform_key(secret_scan.DEFAULT_KEY_PREFIX)


@pytest.mark.parametrize("chunk", [7, 4096, 4 * 1024 * 1024 + 3])
def test_a_token_split_across_fed_chunks_is_found(chunk: int) -> None:
    """The overlap keeps a token whole however the stream happens to be cut."""
    data = b"x\n" * (2 * 1024 * 1024 - 5) + TOKEN.encode() + b"\ny" * 50
    scan = LeakScan("notes.txt", PLATFORM)
    for start in range(0, len(data), chunk):
        scan.feed(data[start : start + chunk])
    assert scan.close() is True


def test_clean_bytes_are_not_a_finding() -> None:
    """A file with no credential shape is clean."""
    scan = LeakScan("notes.txt", PLATFORM)
    scan.feed(b"hello\n" * 1000)
    assert scan.close() is False


class _Reads(io.BytesIO):
    """A seekable handle that records the size of every read asked of it."""

    def __init__(self, data: bytes) -> None:
        """Serve *data*, recording read sizes in `sizes`."""
        super().__init__(data)
        self.sizes: list[int | None] = []

    def read(self, size: int | None = -1) -> bytes:
        """Record *size*, then read."""
        self.sizes.append(size)
        return super().read(size)


def test_a_seekable_archive_is_scanned_without_copying_it() -> None:
    """The server hands a ranged reader; its archive is opened where it lies, never
    read out whole in scan-sized chunks into memory first."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("inner/.netrc")
        info.size = 4
        archive.addfile(info, io.BytesIO(b"x\nx\n"))
    handle = _Reads(buffer.getvalue())
    out: list[str] = []

    scan_archive_file(handle, "repo.tar.gz", len(buffer.getvalue()), 0, PLATFORM, out)

    assert out == ["repo.tar.gz!inner/.netrc: credential file name"]
    assert secret_scan._SCAN_BYTES not in handle.sizes
