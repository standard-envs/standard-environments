"""The shared credential checks: a scan fed in pieces answers as a whole-file scan,
and an archive on a seekable handle is read in place."""

from __future__ import annotations

import io
import random
import tarfile
import time
import zipfile

import pytest

from ge_core import secret_scan
from ge_core.secret_scan import (
    InspectionBudget,
    LeakScan,
    OverBudget,
    platform_key,
    scan_archive_file,
)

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


@pytest.mark.parametrize(
    "unit", [b"-----BEGIN PRIVATE KEY-----\n", b"eyJ-"], ids=["pem", "jwt"]
)
def test_repeated_shape_openings_scan_in_linear_time(unit: bytes) -> None:
    """A tiny upload of repeated openings cannot hold the scanner for seconds."""
    data = unit * (512 * 1024 // len(unit))
    started = time.monotonic()
    scan = LeakScan("notes.txt", PLATFORM)
    scan.feed(data)
    scan.close()
    assert time.monotonic() - started < 2


@pytest.mark.parametrize(
    "secret",
    [
        b"-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
        b'"token": "eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK"',
        b"Authorization: Bearer-ish eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK",
    ],
    ids=["pem", "jwt", "jwt-after-space"],
)
def test_linear_shapes_still_find_keys_and_jwts(secret: bytes) -> None:
    """The linear forms find what the registry shapes found in real files."""
    scan = LeakScan("notes.txt", PLATFORM)
    scan.feed(b"x\n" + secret + b"\n")
    assert scan.close() is True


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


def test_a_zip_with_more_entries_than_the_budget_is_refused_before_it_is_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ZipFile builds every central-directory entry at once, so the count is read
    from the end record and refused before any entry is built."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for index in range(20):
            archive.writestr(f"f{index}.txt", b"x")

    def never(*_args: object, **_kwargs: object) -> None:
        """Fail the test if the archive is listed."""
        raise AssertionError("the central directory was built")

    monkeypatch.setattr(secret_scan.zipfile, "ZipFile", never)
    budget = InspectionBudget(bytes_left=10**9, members_left=10)
    out: list[str] = []
    with pytest.raises(OverBudget, match="too many members"):
        scan_archive_file(
            io.BytesIO(buffer.getvalue()),
            "data.zip",
            len(buffer.getvalue()),
            0,
            PLATFORM,
            out,
            budget,
        )


class _Counted(io.BytesIO):
    """A seekable handle that counts the bytes read from it."""

    def __init__(self, data: bytes) -> None:
        """Serve *data*, counting bytes read in `total`."""
        super().__init__(data)
        self.total = 0

    def read(self, size: int | None = -1) -> bytes:
        """Count, then read."""
        data = super().read(size)
        self.total += len(data)
        return data


def test_an_archive_inside_an_archive_is_read_once() -> None:
    """A member's own seeks re-decompress its archive, so a nested zip listed in
    reverse is copied once rather than re-read from the outer stream per entry."""
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as archive:
        for index in range(50):
            archive.writestr(f"f{index}.txt", random.Random(index).randbytes(2000))
        archive.filelist.reverse()
    padding = random.Random(-1).randbytes(1 << 20)
    outer = io.BytesIO()
    with tarfile.open(fileobj=outer, mode="w:gz") as archive:
        for name, data in (("pad.bin", padding), ("inner.zip", inner.getvalue())):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    handle = _Counted(outer.getvalue())
    out: list[str] = []

    scan_archive_file(handle, "repo.tar.gz", len(outer.getvalue()), 0, PLATFORM, out)

    assert out == []
    assert handle.total < 4 * len(outer.getvalue())
