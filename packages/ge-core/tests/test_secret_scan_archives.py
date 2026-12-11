"""The shared credential checks on archives: read in place, members charged to their
budgets, and every unsafe or unbounded form refused before it is read."""

from __future__ import annotations

import io
import random
import tarfile
import time
import zipfile

import pytest
from secret_scan_support import PLATFORM, TOKEN, tar_of

from ge_cli_core import secret_scan
from ge_cli_core.secret_scan import (
    InspectionBudget,
    OverBudget,
    scan_archive_file,
)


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


def test_a_large_archive_inside_an_archive_is_refused_before_it_is_copied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A nested archive is copied into memory, so past the copy cap it is a finding,
    charged its size (the tar still decompresses it to skip it) but never copied."""
    monkeypatch.setattr(secret_scan, "_MAX_NESTED_COPY_BYTES", 1000)
    inner = tar_of({"a.txt": b"x" * 2000})
    outer = tar_of({"inner.tar": inner}, "w:gz")
    budget = InspectionBudget()
    out: list[str] = []

    scan_archive_file(
        io.BytesIO(outer), "repo.tar.gz", len(outer), 0, PLATFORM, out, budget
    )

    assert out == ["repo.tar.gz!inner.tar: archive too large to inspect"]
    opened = secret_scan._ARCHIVE_OPEN_BYTES  # the outer archive only
    assert budget.bytes_left == secret_scan._MAX_INSPECT_BYTES - len(inner) - opened


def test_an_archives_bytes_are_charged_once() -> None:
    """Each member's bytes and a nested archive's own bytes are charged once, the outer
    archive's packed bytes not at all, and each archive opened a fixed cost."""
    inner = tar_of({"b.txt": b"y" * 300})
    outer = tar_of({"a.txt": b"x" * 100, "inner.tar": inner})
    budget = InspectionBudget()

    scan_archive_file(
        io.BytesIO(outer), "repo.tar", len(outer), 0, PLATFORM, [], budget
    )

    opened = 2 * secret_scan._ARCHIVE_OPEN_BYTES
    spent = secret_scan._MAX_INSPECT_BYTES - budget.bytes_left
    assert spent == 100 + len(inner) + 300 + opened


def test_a_zip_whose_end_record_understates_its_entries_is_refused_unbuilt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count comes from the central directory's own records, so an end record
    claiming one entry does not let twenty be built."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for index in range(20):
            archive.writestr(f"f{index}.txt", b"x")
    data = bytearray(buffer.getvalue())
    end = data.rindex(b"PK\x05\x06")
    data[end + 8 : end + 12] = (1).to_bytes(2, "little") * 2

    def never(*_args: object, **_kwargs: object) -> None:
        """Fail the test if the archive is listed."""
        raise AssertionError("the central directory was built")

    monkeypatch.setattr(secret_scan.zipfile, "ZipFile", never)
    budget = InspectionBudget(bytes_left=10**9, members_left=10)
    with pytest.raises(OverBudget, match="too many members"):
        scan_archive_file(
            io.BytesIO(bytes(data)), "data.zip", len(data), 0, PLATFORM, [], budget
        )


def test_zip_members_are_read_in_file_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """A central directory listed backwards still reads its members front to back, so
    a ranged reader never jumps back per entry."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in ("a.txt", "b.txt", "c.txt"):
            archive.writestr(name, b"x")
        archive.filelist.reverse()
    seen: list[str] = []
    monkeypatch.setattr(
        secret_scan, "scan_file", lambda _handle, where, *_args: seen.append(where)
    )

    scan_archive_file(
        io.BytesIO(buffer.getvalue()), "d.zip", len(buffer.getvalue()), 0, PLATFORM, []
    )

    assert seen == ["d.zip!a.txt", "d.zip!b.txt", "d.zip!c.txt"]


def test_a_zip_name_that_is_not_utf8_is_an_unreadable_archive() -> None:
    """A zip flagging a name as UTF-8 that is not is refused as unreadable, not a
    500."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ab.txt", b"x")
    data = bytearray(buffer.getvalue())
    central = data.rindex(b"PK\x01\x02")
    data[central + 9] |= 0x08  # the general-purpose flags' UTF-8 bit (0x800)
    name = data.index(b"ab.txt", central)
    data[name : name + 2] = b"\xff\xfe"
    out: list[str] = []

    scan_archive_file(io.BytesIO(bytes(data)), "d.zip", len(data), 0, PLATFORM, out)

    assert len(out) == 1 and out[0].startswith("d.zip: unreadable archive")


def test_an_oversized_tar_header_inside_an_archive_is_not_read() -> None:
    """tarfile holds a PAX header whole before it yields a member, so one past the
    cap is refused as unreadable before it is read."""
    pax = {"comment": "x" * (2 * 1024 * 1024)}
    data = tar_of({"a.txt": b"x"}, "w:gz", format=tarfile.PAX_FORMAT, pax_headers=pax)
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "repo.tar.gz", len(data), 0, PLATFORM, out)

    assert len(out) == 1
    assert out[0].startswith("repo.tar.gz: unreadable archive (archive's tar headers")


@pytest.mark.parametrize(
    ("name", "data"),
    [
        (".env", b"x" * 6_000_000),
        ("notes.txt", TOKEN.encode() + b"\n" + b"x" * 6_000_000),
    ],
    ids=["credential-name", "found-early"],
)
def test_a_member_left_after_a_finding_is_still_charged(name: str, data: bytes) -> None:
    """A tar decompresses a skipped member's tail to reach the next one, so a finding
    does not let the rest of the member pass uncharged."""
    archive = tar_of({name: data}, "w:gz")
    budget = InspectionBudget(bytes_left=5_000_000)

    with pytest.raises(OverBudget, match="expands past"):
        scan_archive_file(
            io.BytesIO(archive), "a.tar.gz", len(archive), 0, PLATFORM, [], budget
        )


def test_zip_folders_count_against_the_member_budget() -> None:
    """Each zip's folders spend the shared member budget, so many folder-only zips
    cannot each start from the whole allowance."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for index in range(8):
            archive.writestr(f"d{index}/", b"")
    data = buffer.getvalue()
    budget = InspectionBudget(bytes_left=10**9, members_left=10)

    scan_archive_file(io.BytesIO(data), "a.zip", len(data), 0, PLATFORM, [], budget)
    with pytest.raises(OverBudget, match="too many members"):
        scan_archive_file(io.BytesIO(data), "b.zip", len(data), 0, PLATFORM, [], budget)


def test_a_tar_member_of_an_unknown_type_is_charged_its_size() -> None:
    """tarfile skips an unsupported member's data by decompressing it, so it costs
    the budget as a read file would."""
    info = tarfile.TarInfo("odd")
    info.type = b"Z"
    info.size = 6_000_000
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        archive.addfile(info, io.BytesIO(b"x" * info.size))
    data = buffer.getvalue()
    budget = InspectionBudget(bytes_left=5_000_000)

    with pytest.raises(OverBudget, match="expands past"):
        scan_archive_file(
            io.BytesIO(data), "a.tar.gz", len(data), 0, PLATFORM, [], budget
        )


def test_a_zip_whose_directory_is_not_records_is_refused_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An end record declaring a large directory of zeros is unreadable before
    ZipFile would read that whole directory into memory."""
    zeros = b"\0" * 4096
    end = b"PK\x05\x06" + bytes(4) + (1).to_bytes(2, "little") * 2
    end += len(zeros).to_bytes(4, "little") + (0).to_bytes(4, "little") + bytes(2)
    data = zeros + end

    def never(*_args: object, **_kwargs: object) -> None:
        """Fail the test if the archive is opened."""
        raise AssertionError("ZipFile read the directory")

    monkeypatch.setattr(secret_scan.zipfile, "ZipFile", never)
    out: list[str] = []
    scan_archive_file(io.BytesIO(data), "d.zip", len(data), 0, PLATFORM, out)

    assert out == ["d.zip: unreadable archive (malformed central directory)"]


def test_an_inspection_past_its_deadline_is_refused() -> None:
    """The whole scan has a wall-clock bound, whatever its bytes and members."""
    data = tar_of({"a.txt": b"x"})
    budget = InspectionBudget(deadline=time.monotonic() - 1)

    with pytest.raises(OverBudget, match="took longer than"):
        scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, [], budget)


def test_tar_extended_headers_spend_the_byte_budget() -> None:
    """Each member may carry a header under the cap; together they are still read, so
    they are charged."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        for index in range(20):
            info = tarfile.TarInfo(f"f{index}")
            info.pax_headers = {"comment": "x" * 100_000}
            tar.addfile(info, io.BytesIO(b""))
    data = buffer.getvalue()
    budget = InspectionBudget(bytes_left=1_000_000)

    with pytest.raises(OverBudget, match="expands past"):
        scan_archive_file(
            io.BytesIO(data), "a.tar.gz", len(data), 0, PLATFORM, [], budget
        )


def test_a_zip_directory_is_charged_and_capped_before_zipfile_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ZipFile reads the whole directory into memory, so its bytes spend the budget,
    and past the directory cap the zip is refused unread."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for index in range(3):
            archive.writestr(f"f{index}.txt", b"")
    data = buffer.getvalue()
    directory = sum(46 + len(f"f{index}.txt") for index in range(3))

    budget = InspectionBudget()
    scan_archive_file(io.BytesIO(data), "d.zip", len(data), 0, PLATFORM, [], budget)
    spent = secret_scan._MAX_INSPECT_BYTES - budget.bytes_left
    assert spent == directory + secret_scan._ARCHIVE_OPEN_BYTES

    monkeypatch.setattr(secret_scan, "_MAX_ZIP_DIRECTORY_BYTES", directory - 1)
    out: list[str] = []
    scan_archive_file(io.BytesIO(data), "d.zip", len(data), 0, PLATFORM, out)
    assert out == ["d.zip: zip directory too large to inspect"]


def test_a_zip64_archive_is_read_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ZIP64 end record is followed to the directory start, not past it."""
    buffer = io.BytesIO()
    with monkeypatch.context() as patched:
        patched.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 1)
        with zipfile.ZipFile(buffer, "w") as archive:
            for name in ("a.txt", "b.txt", ".netrc"):
                archive.writestr(name, b"x")
    data = buffer.getvalue()
    assert b"PK\x06\x06" in data  # the ZIP64 end record
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "d.zip", len(data), 0, PLATFORM, out)

    assert out == ["d.zip!.netrc: credential file name"]


def test_an_xz_tar_is_read_under_a_decoder_memory_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tarfile's xz reader sets no memory limit, so an xz tar is decoded here under
    one: within it the members are scanned, past it the archive is unreadable."""
    data = tar_of({"a.txt": b"x", ".netrc": b"x"}, "w:xz")
    out: list[str] = []
    scan_archive_file(io.BytesIO(data), "a.tar.xz", len(data), 0, PLATFORM, out)
    assert out == ["a.tar.xz!.netrc: credential file name"]

    monkeypatch.setattr(secret_scan, "_XZ_MEMLIMIT", 1024 * 1024)
    refused: list[str] = []
    scan_archive_file(io.BytesIO(data), "a.tar.xz", len(data), 0, PLATFORM, refused)
    assert len(refused) == 1 and refused[0].startswith("a.tar.xz: unreadable archive")


def test_every_archive_opened_spends_the_budget() -> None:
    """An empty archive has no member or header to charge, so opening one costs a
    fixed amount; many of them exhaust the budget and its deadline is checked."""
    data = tar_of({})
    budget = InspectionBudget(bytes_left=3 * secret_scan._ARCHIVE_OPEN_BYTES)

    with pytest.raises(OverBudget, match="expands past"):
        for _ in range(4):
            scan_archive_file(
                io.BytesIO(data), "e.tar", len(data), 0, PLATFORM, [], budget
            )


def test_concatenated_xz_streams_are_read_as_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """xz decodes stream after stream (padding between allowed), so a tar split
    across streams is read whole."""
    import lzma

    tar = tar_of({"a.txt": b"x" * 20_000, ".netrc": b"x"})
    half = len(tar) // 2
    data = lzma.compress(tar[:half]) + b"\0" * 4 + lzma.compress(tar[half:])
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "a.tar.xz", len(data), 0, PLATFORM, out)

    assert out == ["a.tar.xz!.netrc: credential file name"]


def test_a_tar_member_name_that_is_not_utf8_is_a_finding_shown_escaped() -> None:
    """tarfile keeps undecodable bytes as surrogates that no JSON response can carry,
    so the member is refused under a name shown with its bytes escaped."""
    info = tarfile.TarInfo("ok")
    info.size = 1
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(info, io.BytesIO(b"x"))
    data = bytearray(buffer.getvalue())
    data[0:2] = b"\xff."  # the member's name field, now not UTF-8
    data[148:156] = b"        "
    data[148:155] = f"{sum(data[:512]):06o}\0".encode()
    out: list[str] = []

    scan_archive_file(io.BytesIO(bytes(data)), "a.tar", len(data), 0, PLATFORM, out)

    assert out == ["a.tar!\\xff.: member name is not UTF-8"]
    out[0].encode("utf-8")


def test_a_package_config_at_an_archive_root_is_read_for_auth() -> None:
    """A `.npmrc` straight inside an archive sits after the `!`, not a `/`."""
    data = tar_of({".npmrc": b"//registry.example/:_authToken=abc\n"})
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert out == ["a.tar!.npmrc: looks like a credential"]


@pytest.mark.parametrize(
    "method", [zipfile.ZIP_LZMA, zipfile.ZIP_BZIP2], ids=["lzma", "bzip2"]
)
def test_a_zip_member_in_an_unbounded_compression_is_refused_unread(
    method: int,
) -> None:
    """zipfile decodes lzma and bzip2 members without an output bound, so such a
    member is a finding rather than opened."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=method) as archive:
        archive.writestr("notes.txt", b"hello")
    data = buffer.getvalue()
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "d.zip", len(data), 0, PLATFORM, out)

    assert out == [f"d.zip!notes.txt: compression method {method} is not inspected"]


def test_a_tar_is_opened_by_its_magic_not_by_guessing() -> None:
    """tarfile's guess reads legacy .lzma data with no dictionary limit; only gzip,
    bzip2 and xz magic open a compressed tar, so such data is unreadable."""
    import lzma

    data = lzma.compress(tar_of({".netrc": b"x"}), format=lzma.FORMAT_ALONE)
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert len(out) == 1 and out[0].startswith("a.tar: unreadable archive")


def test_a_sparse_tar_member_is_refused_before_it_is_parsed() -> None:
    """tarfile reads a sparse member's map without bound, and no task needs one."""
    info = tarfile.TarInfo("sparse")
    info.type = tarfile.GNUTYPE_SPARSE
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(info)
    data = buffer.getvalue()
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert out == ["a.tar: unreadable archive (archive holds a sparse member; refused)"]


def _sparse_chain(blocks: int) -> bytes:
    """An old-GNU sparse member whose map runs on through *blocks* extension blocks."""
    info = tarfile.TarInfo("sparse")
    info.type = tarfile.GNUTYPE_SPARSE
    header = bytearray(info.tobuf(tarfile.GNU_FORMAT))
    header[482] = 1  # isextended: another map block follows
    header[148:156] = b" " * 8
    header[148:155] = b"%06o\0" % sum(header)
    extension = bytearray(tarfile.BLOCKSIZE)
    extension[504] = 1
    return bytes(header) + bytes(extension) * blocks + bytes(2 * tarfile.BLOCKSIZE)


@pytest.mark.parametrize(
    "pax",
    [
        {"GNU.sparse.major": "1", "GNU.sparse.minor": "0", "GNU.sparse.realsize": "9"},
        {"GNU.sparse.map": "0,1", "GNU.sparse.size": "9"},
        {"GNU.sparse.size": "9", "GNU.sparse.numblocks": "1"},
        {"GNU.sparse.name": "x"},
    ],
    ids=["pax-1.0", "pax-0.1", "pax-0.0", "any-key"],
)
def test_every_pax_sparse_form_is_refused_before_its_map_is_read(
    pax: dict[str, str],
) -> None:
    """tarfile reads a PAX sparse map from the member's data blocks, outside every
    cap; any `GNU.sparse.*` key refuses the member."""
    info = tarfile.TarInfo("sparse")
    info.pax_headers = pax
    info.size = 6
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        tar.addfile(info, io.BytesIO(b"1\n0\n1\n"))
    data = buffer.getvalue()
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert out == ["a.tar: unreadable archive (archive holds a sparse member; refused)"]


def test_an_old_gnu_sparse_map_chain_is_refused_at_its_first_block() -> None:
    """A map chained through 10,000 blocks is refused before tarfile reads one."""
    data = _sparse_chain(10_000)
    out: list[str] = []
    budget = InspectionBudget()

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out, budget)

    assert out == ["a.tar: unreadable archive (archive holds a sparse member; refused)"]


def test_a_hardlink_with_a_credential_name_is_a_finding() -> None:
    """Extracting a hardlink named `.env` writes its target's bytes there, so the
    link's own name is checked."""
    target = tarfile.TarInfo("payload")
    target.size = 6
    link = tarfile.TarInfo(".env")
    link.type = tarfile.LNKTYPE
    link.linkname = "payload"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        tar.addfile(target, io.BytesIO(b"opaque"))
        tar.addfile(link)
    data = buffer.getvalue()
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert out == ["a.tar!.env: credential file name"]


def test_a_plain_tar_whose_first_name_starts_bzh_is_read_as_a_tar() -> None:
    """bzip2's magic, `BZh`, can also start a plain tar's first member name; a failed
    bzip2 open falls back to reading a plain tar."""
    data = tar_of({"BZhello.txt": b"hi", ".env": b"A=1"})
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert out == ["a.tar!.env: credential file name"]
