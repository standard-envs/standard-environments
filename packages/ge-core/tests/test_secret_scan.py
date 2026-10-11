"""The shared credential checks: a scan fed in pieces answers as a whole-file scan,
and an archive on a seekable handle is read in place."""

from __future__ import annotations

import io
import random
import re
import tarfile
import time
import tomllib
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


def _tar(files: dict[str, bytes], mode: str = "w", **kwargs: object) -> bytes:
    """A tar (gzipped under `w:gz`) holding *files* by path."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode, **kwargs) as archive:  # type: ignore[call-overload]
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_a_large_archive_inside_an_archive_is_refused_before_it_is_copied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A nested archive is copied into memory, so past the copy cap it is a finding,
    charged its size (the tar still decompresses it to skip it) but never copied."""
    monkeypatch.setattr(secret_scan, "_MAX_NESTED_COPY_BYTES", 1000)
    inner = _tar({"a.txt": b"x" * 2000})
    outer = _tar({"inner.tar": inner}, "w:gz")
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
    inner = _tar({"b.txt": b"y" * 300})
    outer = _tar({"a.txt": b"x" * 100, "inner.tar": inner})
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
    data = _tar({"a.txt": b"x"}, "w:gz", format=tarfile.PAX_FORMAT, pax_headers=pax)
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
    archive = _tar({name: data}, "w:gz")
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


def test_the_compiled_allow_matcher_agrees_with_fnmatch() -> None:
    """One compiled pattern answers as each glob would through fnmatchcase."""
    import fnmatch

    patterns = ["environment/repo.tar.gz!*", "tests/*.env", "a?c[0-9]"]
    paths = ["environment/repo.tar.gz!x/y", "tests/a.env", "tests/A.ENV", "abc1", "abc"]
    allowed = secret_scan.allow_matcher(patterns)

    for path in paths:
        expected = any(fnmatch.fnmatchcase(path, p) for p in patterns)
        assert allowed(path) is expected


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


@pytest.mark.parametrize(
    ("path", "secret"),
    [
        (".env", True),
        ("app/.env.local", True),
        ("app/prod.env", True),
        (".env.example", False),
        ("app/.env.local.sample", False),
        ("x.env.template", False),
        (".env.dist", False),
        (".env." + "a." * 40 + "nope", True),
    ],
)
def test_dotenv_templates_ship_and_other_dotenv_files_do_not(
    path: str, secret: bool
) -> None:
    """Templates carry placeholders; every other dotenv name is a credential file,
    and a long dotted name is answered at once."""
    started = time.monotonic()
    assert secret_scan.secret_name(path) is secret
    assert time.monotonic() - started < 0.5


@pytest.mark.parametrize(
    ("text", "found"),
    [
        (b"prefix-eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK", True),
        (b"a.eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK", True),
        (b"xeyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK", False),
        (b"eyJ-" * 100 + b"eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK", True),
    ],
    ids=["after-hyphen", "after-dot", "inside-a-word", "after-a-run"],
)
def test_a_jwt_is_found_at_every_word_boundary(text: bytes, found: bool) -> None:
    """As the registry's `\\beyJ` shape: after a hyphen or a dot, behind a run of
    hyphenated `eyJ`s, and never in the middle of a word."""
    scan = LeakScan("notes.txt", PLATFORM)
    scan.feed(b"x " + text + b"\n")
    assert scan.close() is found


def test_an_inspection_past_its_deadline_is_refused() -> None:
    """The whole scan has a wall-clock bound, whatever its bytes and members."""
    data = _tar({"a.txt": b"x"})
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
    data = _tar({"a.txt": b"x", ".netrc": b"x"}, "w:xz")
    out: list[str] = []
    scan_archive_file(io.BytesIO(data), "a.tar.xz", len(data), 0, PLATFORM, out)
    assert out == ["a.tar.xz!.netrc: credential file name"]

    monkeypatch.setattr(secret_scan, "_XZ_MEMLIMIT", 1024 * 1024)
    refused: list[str] = []
    scan_archive_file(io.BytesIO(data), "a.tar.xz", len(data), 0, PLATFORM, refused)
    assert len(refused) == 1 and refused[0].startswith("a.tar.xz: unreadable archive")


def test_findings_past_the_caps_are_counted_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paths can repeat a long ancestry per finding, so past the count or byte cap the
    rest are only counted."""
    monkeypatch.setattr(secret_scan, "_MAX_FINDINGS", 3)
    data = _tar({f"d{index}/.env": b"" for index in range(5)})
    out = secret_scan.Findings()

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert out == [f"a.tar!d{index}/.env: credential file name" for index in range(3)]
    assert out.omitted == 2

    monkeypatch.setattr(secret_scan, "_MAX_FINDING_BYTES", 40)
    capped = secret_scan.Findings()
    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, capped)
    assert (capped, capped.omitted) == (["a.tar!d0/.env: credential file name"], 4)


def test_every_archive_opened_spends_the_budget() -> None:
    """An empty archive has no member or header to charge, so opening one costs a
    fixed amount; many of them exhaust the budget and its deadline is checked."""
    data = _tar({})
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

    tar = _tar({"a.txt": b"x" * 20_000, ".netrc": b"x"})
    half = len(tar) // 2
    data = lzma.compress(tar[:half]) + b"\0" * 4 + lzma.compress(tar[half:])
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "a.tar.xz", len(data), 0, PLATFORM, out)

    assert out == ["a.tar.xz!.netrc: credential file name"]


def test_allowed_findings_never_count_toward_the_refused_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Findings an allow glob names are listed apart under their own cap, so many
    allowed findings leave nothing refused."""
    monkeypatch.setattr(secret_scan, "_MAX_FINDINGS", 3)
    data = _tar({f"d{index}/.env": b"" for index in range(5)} | {"x/.netrc": b""})
    out = secret_scan.Findings(["a.tar!d*"])

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert list(out) == ["a.tar!x/.netrc: credential file name"]
    assert (len(out.allowed), out.allowed.omitted) == (3, 2)


def test_task_toml_findings_are_capped_as_the_document_is_walked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long table key over many literal secrets is counted past the cap, never
    gathered whole first."""
    monkeypatch.setattr(secret_scan, "_MAX_FINDINGS", 2)
    entries = ", ".join('{api_key = "x"}' for _ in range(5))
    data = f"[{'k' * 50}]\nitems = [{entries}]\n".encode()
    out = secret_scan.Findings()

    secret_scan.toml_secrets(data, out)

    assert (len(out), out.omitted) == (2, 3)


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


def test_a_path_never_reads_as_the_count_of_omitted_findings() -> None:
    """Findings past the caps are counted in a field, so no path can read as it."""
    out = secret_scan.Findings()

    secret_scan.add_finding(
        out, "more findings not listed: 5.env", "credential file name"
    )
    secret_scan.add_finding(out, "b.env", "credential file name")

    assert out == [
        "more findings not listed: 5.env: credential file name",
        "b.env: credential file name",
    ]
    assert out.omitted == 0


def test_a_package_config_at_an_archive_root_is_read_for_auth() -> None:
    """A `.npmrc` straight inside an archive sits after the `!`, not a `/`."""
    data = _tar({".npmrc": b"//registry.example/:_authToken=abc\n"})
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


def test_a_glob_for_everything_in_an_archive_allows_the_archive_itself() -> None:
    """`X!*` names what X holds; a finding about X itself, such as the server's
    nested-archive notice, is allowed by it too."""
    out = secret_scan.Findings(["environment/repo.tar.gz!*"])

    secret_scan.add_finding(
        out, "environment/repo.tar.gz", "nested archive not scanned"
    )
    secret_scan.add_finding(out, "environment/repo.tar.gz.bak", "credential file name")

    assert out.allowed == ["environment/repo.tar.gz: nested archive not scanned"]
    assert out == ["environment/repo.tar.gz.bak: credential file name"]


def test_a_summary_counts_findings_past_a_long_first_one() -> None:
    """One finding can fill the byte cap; the summary still says how many follow."""
    out = secret_scan.Findings()
    out.append("a.env: credential file name")
    out.omitted = 1

    assert secret_scan.refusal_summary(out) == "a.env: credential file name; and 1 more"


def test_a_token_across_the_scan_window_boundary_is_found() -> None:
    """Windows are scanned every 4 MiB; the overlap carries a token cut by that
    boundary into the next window."""
    window = secret_scan._SCAN_BYTES
    data = b"x" * (window - 11) + b" " + TOKEN.encode() + b"\n"
    scan = LeakScan("notes.txt", PLATFORM)
    for start in range(0, len(data), 1024 * 1024):
        scan.feed(data[start : start + 1024 * 1024])
    assert scan.close() is True


def test_a_deeply_dotted_task_toml_is_refused_unparsed() -> None:
    """tomllib builds a table per dotted part, far past the bytes; past the depth
    the file is refused outright, never a finding a glob could allow."""
    data = ("a" + ".a" * 10_000 + ' = "x"\n').encode()
    out = secret_scan.Findings(["task.toml"])
    started = time.monotonic()

    refusal = secret_scan.task_toml_refusal(len(data), data)
    secret_scan.toml_secrets(data, out)

    assert refusal == "task.toml nests past 64 levels"
    assert out == [] and out.allowed == []
    assert time.monotonic() - started < 1


def test_a_tar_is_opened_by_its_magic_not_by_guessing() -> None:
    """tarfile's guess reads legacy .lzma data with no dictionary limit; only gzip,
    bzip2 and xz magic open a compressed tar, so such data is unreadable."""
    import lzma

    data = lzma.compress(_tar({".netrc": b"x"}), format=lzma.FORMAT_ALONE)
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


def test_an_allow_glob_matches_a_finding_path_whatever_its_diagnostic_says() -> None:
    """A diagnostic may itself hold ": ", so the path is matched as given, never cut
    back out of the finding text."""
    out = secret_scan.Findings(["environment/bad.tar"])

    secret_scan.add_finding(
        out, "environment/bad.tar", "unreadable archive (method gz: bad: header)"
    )

    assert out == []
    assert out.allowed == [
        "environment/bad.tar: unreadable archive (method gz: bad: header)"
    ]


def test_a_long_uppercase_key_is_checked_in_linear_time() -> None:
    """A 32K uppercase key once took seconds to normalize while holding the GIL; it
    is now normalized in linear time."""
    from ge_core import scrubber

    key = "A" * 32 * 1024
    started = time.monotonic()

    out = secret_scan.Findings()
    secret_scan.toml_secrets(f'{key} = "x"\n'.encode(), out)
    normalized = scrubber._normalized_key(key + "b")

    assert out == [] and normalized == "a" * (len(key) - 1) + "_ab"
    assert time.monotonic() - started < 1
    assert scrubber._normalized_key("HTTPServerAPIKey") == "http_server_api_key"


def test_a_key_of_punctuation_and_api_key_is_sensitive() -> None:
    """Every key is normalized, however long, so punctuation cannot hide a name."""
    key = "-" * 257 + "API_KEY"
    out = secret_scan.Findings()

    secret_scan.toml_secrets(f'"{key}" = "real-value"\n'.encode(), out)

    assert out == [f"task.toml: {key} holds a literal secret"]


def test_a_key_nested_in_escapes_is_unescaped_in_linear_time() -> None:
    """Each `\\u005c` layer once cost a full pass over the key; a 256 KiB key of
    them decodes in one."""
    from ge_core import scrubber

    layers = secret_scan.MAX_TASK_TOML_BYTES // 5
    key = "\\u005c" + "u005c" * layers + "u0041"
    started = time.monotonic()

    assert scrubber._normalized_key(key) == "a"
    assert time.monotonic() - started < 1


def test_unescaping_in_one_pass_matches_repeated_passes() -> None:
    """The one-pass decoder reaches what decoding until nothing changes reached."""
    from ge_core import scrubber

    def repeated(key: str) -> str:
        """Decode every escape, pass after pass, until a pass changes nothing."""
        pattern = re.compile(r"\\u([0-9a-fA-F]{4})")
        while (decoded := pattern.sub(lambda m: chr(int(m[1], 16)), key)) != key:
            key = decoded
        return key

    pieces = ["\\", "u", "0", "05", "5c", "c", "75", "41", "A", "f", "x", "\\u005c"]
    rng = random.Random(810)
    for _ in range(20_000):
        key = "".join(rng.choice(pieces) for _ in range(rng.randrange(1, 16)))
        assert scrubber._unescaped(key) == repeated(key), key


_VALID_TOML = {
    "url": b'url = "https://' + b"a." * 100 + b'com"\n',
    "comment": b"# " + b"x." * 100 + b'\n[task]\nname = "a/b"\n',
    "versions": b"versions = [" + b", ".join([b'"1.2.3"'] * 40) + b"]\n",
    "floats": b"floats = [" + b", ".join([b"1.5"] * 100) + b"]\n",
    "literal": b"lit = '" + b"a." * 100 + b"'\n",
    "multiline": b'ml = """\n' + b"a." * 100 + b'\n"""\n',
    "multiline-literal": b"mll = '''" + b"a." * 100 + b"'''\n",
    "escaped-quote": b'esc = "\\"' + b"a." * 100 + b'"\n',
    "quoted-key": b'"key' + b".x" * 100 + b'" = 1\n',
    "tables": b'[a.b.c]\nx = {y.z = 1.5, w = "q.q"}\n[[arr.of.tables]]\nk = 1\n',
}
_DEEP_TOML = {
    "dotted-key": b"a" + b".a" * 100 + b' = "x"\n',
    "header": b"[" + b"a." * 100 + b"a]\n",
    "array-header": b"[[" + b"a." * 100 + b"a]]\n",
    "quoted-parts": b'"x"' + b'."y"' * 100 + b" = 1\n",
    "arrays": b"x = " + b"[" * 100 + b"]" * 100 + b"\n",
    "inline-table": b"x = {a = 1, " + b"b." * 100 + b"c = 2}\n",
    "after-escaped-close": b'm = """a \\""" b"""\n' + b"a" + b".a" * 100 + b" = 1\n",
}


@pytest.mark.parametrize("data", _VALID_TOML.values(), ids=_VALID_TOML.keys())
def test_dots_in_strings_comments_and_values_are_not_nesting(data: bytes) -> None:
    """Only key and header dots and open brackets nest, so a valid task.toml with a
    long URL, prose or a version array is never refused outright."""
    tomllib.loads(data.decode())

    assert secret_scan.task_toml_refusal(len(data), data) is None


@pytest.mark.parametrize("data", _DEEP_TOML.values(), ids=_DEEP_TOML.keys())
def test_nesting_in_keys_headers_and_brackets_is_refused(data: bytes) -> None:
    """Each structural form past 64 levels is refused, however its parts are quoted."""
    assert secret_scan.task_toml_refusal(len(data), data) == (
        "task.toml nests past 64 levels"
    )


def test_allow_globs_past_their_matching_budget_are_refused() -> None:
    """Long globs against many long finding paths could hold a worker for minutes;
    the matching work is charged, and past its budget the push is refused."""
    globs = ["*" + "a" * 96 + "b"] * secret_scan.MAX_ALLOW_GLOBS
    out = secret_scan.Findings(globs)
    started = time.monotonic()

    with pytest.raises(secret_scan.AllowWorkSpent):
        for index in range(5000):
            secret_scan.add_finding(out, f"{index}{'x' * 4090}.env", "credential")

    assert time.monotonic() - started < 5


def test_a_plain_tar_whose_first_name_starts_bzh_is_read_as_a_tar() -> None:
    """bzip2's magic, `BZh`, can also start a plain tar's first member name; a failed
    bzip2 open falls back to reading a plain tar."""
    data = _tar({"BZhello.txt": b"hi", ".env": b"A=1"})
    out: list[str] = []

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert out == ["a.tar!.env: credential file name"]


@pytest.mark.parametrize(
    "shape",
    [
        lambda n: b"a" + b".a" * n + b" = 1\n",
        lambda n: b"[a" + b".a" * n + b"]\n",
        lambda n: b"x = " + b"[" * n + b"]" * n + b"\n",
    ],
    ids=["dotted-key", "header", "arrays"],
)
def test_the_toml_depth_bound_is_inclusive(shape) -> None:
    """Exactly 64 levels is checked as usual; 65 is refused."""
    at, past = shape(64), shape(65)

    assert secret_scan.task_toml_refusal(len(at), at) is None
    assert secret_scan.task_toml_refusal(len(past), past) == (
        "task.toml nests past 64 levels"
    )


@pytest.mark.parametrize(
    ("value", "found"),
    [
        ("${OPENAI_API_KEY}", False),
        ("${OPENAI_API_KEY:-}", False),
        ("${OPENAI_API_KEY:-vendor-secret-with-no-known-prefix}", True),
    ],
    ids=["placeholder", "empty-default", "literal-default"],
)
def test_a_nonempty_placeholder_default_is_a_literal(value: str, found: bool) -> None:
    """The default stands in whenever the variable is unset, so it is the value
    shipped: only `${NAME}` and `${NAME:-}` hold no secret."""
    out = secret_scan.Findings()

    secret_scan.toml_secrets(
        f'[verifier.env]\nOPENAI_API_KEY = "{value}"\n'.encode(), out
    )

    assert bool(out) is found


@pytest.mark.parametrize(
    ("name", "line", "found"),
    [
        (".npmrc", "//registry.npmjs.org/:_authToken=${NPM_TOKEN}", False),
        (".npmrc", "//registry.npmjs.org/:_authToken = ${NPM_TOKEN:-}", False),
        (".npmrc", "//registry.npmjs.org/:_authToken=${NPM_TOKEN:-npm-secret}", True),
        (".npmrc", "//registry.npmjs.org/:_authToken=npm-secret", True),
        (".pypirc", "password = ${PYPI_PASSWORD}", False),
        (".pypirc", "password = hunter2", True),
    ],
    ids=[
        "npm-env",
        "npm-empty-default",
        "npm-default",
        "npm-literal",
        "pypi-env",
        "pypi-literal",
    ],
)
def test_a_package_config_may_name_its_token_by_environment_variable(
    name: str, line: str, found: bool
) -> None:
    """npm documents `${NPM_TOKEN}` for a committed `.npmrc`; such a line holds no
    secret, while any literal, or a nonempty default, is one."""
    data = f"registry=https://registry.npmjs.org/\n{line}\n".encode()
    out: list[str] = []

    secret_scan.scan_file(
        io.BytesIO(data), f"environment/{name}", len(data), 0, PLATFORM, out
    )

    assert bool(out) is found


@pytest.mark.parametrize(
    "line",
    [
        'api_key = ["vendor-secret"]',
        'api_key = { value = "vendor-secret" }',
        "account_id = 123456789012",
    ],
    ids=["list", "table", "number"],
)
def test_a_non_string_value_under_a_sensitive_key_is_a_finding(line: str) -> None:
    """A list or table under a credential name could hold one in any element, so
    any value there but a string is refused."""
    out = secret_scan.Findings()

    secret_scan.toml_secrets(f"[verifier.env]\n{line}\n".encode(), out)

    assert out == [
        f"task.toml: verifier.env.{line.split()[0]} holds a non-string value"
    ]


@pytest.mark.parametrize(
    ("name", "line"),
    [(".pypirc", "password ="), (".npmrc", "//registry.npmjs.org/:_authToken=")],
    ids=["pypi", "npm"],
)
def test_an_empty_package_auth_value_is_not_a_finding(name: str, line: str) -> None:
    """An auth line left empty holds no secret."""
    data = f"{line}\n".encode()
    out: list[str] = []

    secret_scan.scan_file(
        io.BytesIO(data), f"environment/{name}", len(data), 0, PLATFORM, out
    )

    assert out == []


def test_a_task_toml_that_cannot_be_parsed_is_refused_not_passed() -> None:
    """A task.toml the scan cannot read returns why, so the caller refuses it rather
    than taking it as clean with its keys unchecked."""
    out = secret_scan.Findings()

    broken = secret_scan.toml_secrets(b'api_key = "opaque-1"\n[broken\n', out)
    binary = secret_scan.toml_secrets(b"api_key = '\xff'\n", out)

    assert broken is not None and broken.startswith("task.toml is not valid TOML")
    assert binary == (
        "task.toml is not UTF-8, so its keys cannot be checked for credentials"
    )
    assert secret_scan.toml_secrets(b'name = "x"\n', out) is None
