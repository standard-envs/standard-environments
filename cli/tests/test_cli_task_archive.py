"""Tests for standalone safe streaming extraction of task archives."""

from __future__ import annotations

import errno
import gzip
import io
import os
import stat
import tarfile
from pathlib import Path

import httpx
import pytest

from ge_cli import _push, _task_archive

URL = "https://ge.test/api/ge"
LOGIN = _push.Login(url=URL, key="ge-sk-0123456789ab." + "s" * 32)
TASK_ID = "eaa8e795-7d16-4670-99c9-a1c378b141aa"
TASK_TOML = b'schema_version = "1.4"\n[task]\nname = "acme/widget"\n'


def _tar_gz(
    entries: list[tuple[str, bytes, bytes, int, str]],
) -> bytes:
    """Build custom tar.gz bytes from `(name, body, type, mode, linkname)` tuples."""
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive,
    ):
        for name, body, kind, mode, linkname in entries:
            has_ctrl = any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
            info = tarfile.TarInfo("placeholder" if has_ctrl else name)
            if has_ctrl:
                info.pax_headers = {"path": name}
            info.type = kind
            info.mode = mode
            info.uid = 1000
            info.gid = 1000
            info.uname = "alice"
            info.gname = "staff"
            info.mtime = 1700000000
            info.linkname = linkname
            if kind == tarfile.REGTYPE:
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
            else:
                info.size = 0
                archive.addfile(info)
    return buf.getvalue()


def _valid_archive(
    extra: list[tuple[str, bytes, bytes, int, str]] | None = None,
) -> bytes:
    """Build a valid task tar.gz with binary bytes, executable script, and task.toml."""
    entries: list[tuple[str, bytes, bytes, int, str]] = [
        ("assets", b"", tarfile.DIRTYPE, 0o2777, ""),
        ("assets/binary.dat", b"\x00\xff\x80\x01", tarfile.REGTYPE, 0o666, ""),
        ("solution", b"", tarfile.DIRTYPE, 0o755, ""),
        ("solution/solve.sh", b"#!/bin/sh\nexit 0\n", tarfile.REGTYPE, 0o4755, ""),
        ("task.toml", TASK_TOML, tarfile.REGTYPE, 0o644, ""),
    ]
    if extra:
        entries.extend(extra)
    return _tar_gz(entries)


def _client(
    payload: bytes, status: int = 200, *, calls: list[httpx.Request] | None = None
) -> httpx.Client:
    """Return a mock HTTP client serving *payload* on `/tasks/{id}/archive`."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the mock archive response."""
        if calls is not None:
            calls.append(request)
        if status != 200:
            return httpx.Response(status, json={"detail": f"status {status}"})
        return httpx.Response(
            200,
            stream=httpx.ByteStream(payload),
            headers={"content-type": "application/gzip"},
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_pull_archive_extracts_binary_and_executable_and_preserves_existing(
    tmp_path: Path,
) -> None:
    """Extraction restores binary bytes and modes, and refuses existing paths."""
    dest = tmp_path / "widget"
    with _client(_valid_archive()) as client:
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )

    assert (dest / "assets" / "binary.dat").read_bytes() == b"\x00\xff\x80\x01"
    assert stat.S_IMODE((dest / "assets" / "binary.dat").stat().st_mode) == 0o644
    assert stat.S_IMODE((dest / "solution" / "solve.sh").stat().st_mode) == 0o755
    assert stat.S_IMODE((dest / "assets").stat().st_mode) == 0o755
    assert [p.name for p in tmp_path.iterdir()] == ["widget"]

    # Pre-existing directory or dangling symlink fails before any HTTP request.
    calls: list[httpx.Request] = []
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing-target")
    with _client(_valid_archive(), calls=calls) as client:
        with pytest.raises(_push.PushRefused, match="exists"):
            _task_archive.pull_archive(
                LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
            )
        with pytest.raises(_push.PushRefused, match="exists"):
            _task_archive.pull_archive(
                LOGIN, client, TASK_ID, dangling, expected_task_name="acme/widget"
            )
    assert calls == []
    assert (dest / "assets" / "binary.dat").read_bytes() == b"\x00\xff\x80\x01"
    assert dangling.is_symlink()


def test_pull_archive_refuses_empty_directory_without_clobbering(
    tmp_path: Path,
) -> None:
    """An existing empty destination directory is never clobbered."""
    empty = tmp_path / "empty"
    empty.mkdir()
    calls: list[httpx.Request] = []
    with (
        _client(_valid_archive(), calls=calls) as client,
        pytest.raises(_push.PushRefused, match="exists"),
    ):
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, empty, expected_task_name="acme/widget"
        )
    assert calls == []
    assert empty.is_dir() and list(empty.iterdir()) == []


@pytest.mark.parametrize(
    ("name", "kind", "linkname"),
    [
        ("../escape.txt", tarfile.REGTYPE, ""),
        ("a/../b.txt", tarfile.REGTYPE, ""),
        ("/etc/passwd", tarfile.REGTYPE, ""),
        ("./task.toml", tarfile.REGTYPE, ""),
        ("a//b.txt", tarfile.REGTYPE, ""),
        ("a\\b.txt", tarfile.REGTYPE, ""),
        ("C:foo.txt", tarfile.REGTYPE, ""),
        ("bad\x00name.txt", tarfile.REGTYPE, ""),
        ("bad\x01name.txt", tarfile.REGTYPE, ""),
        (".git", tarfile.DIRTYPE, ""),
        (".git/config", tarfile.REGTYPE, ""),
        (".git/hooks/fsmonitor-watchman", tarfile.REGTYPE, ""),
        ("nested/.GIT/HEAD", tarfile.REGTYPE, ""),
        (".hg/hgrc", tarfile.REGTYPE, ""),
        (".svn/entries", tarfile.REGTYPE, ""),
        ("link.sh", tarfile.SYMTYPE, "solution/solve.sh"),
        ("hard.sh", tarfile.LNKTYPE, "solution/solve.sh"),
        ("pipe", tarfile.FIFOTYPE, ""),
        ("devchr", tarfile.CHRTYPE, ""),
        ("devblk", tarfile.BLKTYPE, ""),
    ],
)
def test_pull_archive_refuses_unsafe_members_and_cleans_staging(
    tmp_path: Path, name: str, kind: bytes, linkname: str
) -> None:
    """Traversal, non-canonical, link, and device entries fail with clean staging."""
    payload = _valid_archive([(name, b"bad", kind, 0o644, linkname)])
    dest = tmp_path / "out"
    with _client(payload) as client, pytest.raises(_push.PushRefused):
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert not os.path.lexists(dest)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "name",
    [
        "filename::$DATA",
        "bad:stream",
        "what?.txt",
        "trailing ",
        "trailing.",
        "dir /file.txt",
        "dir./file.txt",
        "CON",
        "con.txt",
        "CON .txt",
        "NUL.toml",
        "LPT1.sh",
    ],
)
def test_pull_archive_windows_name_rules_scoped_to_nt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Windows-only reserved names/chars fail on nt while POSIX allows valid names."""
    monkeypatch.setattr(_task_archive, "_is_windows", lambda: True)
    payload = _valid_archive([(name, b"bad", tarfile.REGTYPE, 0o644, "")])
    dest = tmp_path / "out"
    with _client(payload) as client, pytest.raises(_push.PushRefused, match="unsafe"):
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert not os.path.lexists(dest)


def test_pull_archive_allows_valid_posix_names_that_differ_on_windows(
    tmp_path: Path,
) -> None:
    """POSIX pulls succeed for server-accepted POSIX names like `tests/aux.py`."""
    payload = _valid_archive(
        [
            ("tests/aux.py", b"x = 1\n", tarfile.REGTYPE, 0o644, ""),
            ("data/v1:meta.json", b"{}", tarfile.REGTYPE, 0o644, ""),
        ]
    )
    dest = tmp_path / "widget"
    with _client(payload) as client:
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert (dest / "tests" / "aux.py").read_text() == "x = 1\n"
    assert (dest / "data" / "v1:meta.json").read_text() == "{}"


def test_pull_archive_cleans_created_parent_directories_on_failure(
    tmp_path: Path,
) -> None:
    """A failed pull removes newly created empty parent directories."""
    existing = tmp_path / "existing"
    existing.mkdir()
    dest = existing / "a" / "b" / "c" / "out"
    with _client(b"", status=404) as client, pytest.raises(_push.PushRefused):
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert existing.is_dir()
    assert list(existing.iterdir()) == []


def test_pull_archive_resolves_parent_through_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relative `..` after a symlink resolves through the symlink target."""
    base = tmp_path / "target-base"
    inner = base / "inner"
    inner.mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    (work / "link").symlink_to(inner)
    monkeypatch.chdir(work)

    dest = Path("link") / ".." / "out"
    with _client(_valid_archive()) as client:
        published = _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert published == base.resolve() / "out"
    assert (base / "out" / "task.toml").is_file()
    assert not (work / "out").exists()


@pytest.mark.parametrize(
    "extra",
    [
        [("task.toml", TASK_TOML, tarfile.REGTYPE, 0o644, "")],
        [("TASK.TOML", TASK_TOML, tarfile.REGTYPE, 0o644, "")],
        [("Assets", b"", tarfile.DIRTYPE, 0o755, "")],
        [
            ("Caf\xe9.txt", b"a", tarfile.REGTYPE, 0o644, ""),
            ("Cafe\u0301.txt", b"b", tarfile.REGTYPE, 0o644, ""),
        ],
        [
            ("collide", b"file", tarfile.REGTYPE, 0o644, ""),
            ("collide/child.txt", b"child", tarfile.REGTYPE, 0o644, ""),
        ],
        [
            ("collide/child.txt", b"child", tarfile.REGTYPE, 0o644, ""),
            ("collide", b"file", tarfile.REGTYPE, 0o644, ""),
        ],
        [
            ("foo/a.txt", b"a", tarfile.REGTYPE, 0o644, ""),
            ("FOO/b.txt", b"b", tarfile.REGTYPE, 0o644, ""),
        ],
        [
            ("foo/a.txt", b"a", tarfile.REGTYPE, 0o644, ""),
            ("FOO", b"", tarfile.DIRTYPE, 0o755, ""),
        ],
    ],
)
def test_pull_archive_refuses_duplicates_and_path_conflicts(
    tmp_path: Path, extra: list[tuple[str, bytes, bytes, int, str]]
) -> None:
    """Duplicate paths, case/NFC aliases, and file-vs-dir conflicts are rejected."""
    payload = _valid_archive(extra)
    dest = tmp_path / "out"
    with _client(payload) as client, pytest.raises(_push.PushRefused):
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert not os.path.lexists(dest)
    assert list(tmp_path.iterdir()) == []


def test_pull_archive_refuses_truncated_gzip_trailer_and_cleans_staging(
    tmp_path: Path,
) -> None:
    """A gzip stream missing its trailer fails verification cleanly."""
    valid = _valid_archive()
    # Chop last 4 bytes (ISIZE trailer) so tar EOF is intact while gzip is truncated.
    truncated = valid[:-4]
    dest = tmp_path / "out"
    with (
        _client(truncated) as client,
        pytest.raises(_push.PushRefused, match="archive"),
    ):
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert not os.path.lexists(dest)
    assert list(tmp_path.iterdir()) == []


def test_pull_archive_refuses_mismatched_task_toml_identity(tmp_path: Path) -> None:
    """Publishing aborts if extracted task.toml identity differs from selected task."""
    dest = tmp_path / "out"
    with (
        _client(_valid_archive()) as client,
        pytest.raises(_push.PushRefused, match="task.toml"),
    ):
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="other/name"
        )
    assert not os.path.lexists(dest)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("status", [401, 404, 409, 503])
def test_pull_archive_surfaces_http_errors_and_cleans_staging(
    tmp_path: Path, status: int
) -> None:
    """Non-200 archive responses raise PushRefused and remove only owned staging."""
    sibling = tmp_path / "keep.txt"
    sibling.write_text("keep")
    dest = tmp_path / "out"
    with (
        _client(b"", status=status) as client,
        pytest.raises(_push.PushRefused, match=f"status {status}"),
    ):
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert [p.name for p in tmp_path.iterdir()] == ["keep.txt"]


def test_pull_archive_explains_how_to_retry_a_prepaid_refusal(tmp_path: Path) -> None:
    """A bare 402 tells the user where an owner can add credit."""
    dest = tmp_path / "checkout"
    with (
        _client(b"", status=402) as client,
        pytest.raises(_push.PushRefused, match="add credit in Settings → Charges"),
    ):
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert not dest.exists()


def test_pull_archive_preserves_local_os_error_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local disk errors during extraction report their OS error, not corruption."""
    dest = tmp_path / "out"
    orig_chmod = os.chmod

    def fail_chmod(path: Path | str, mode: int) -> None:
        """Simulate ENOSPC/EACCES when setting permissions inside staging."""
        if Path(path).name == "binary.dat":
            raise OSError(errno.ENOSPC, "No space left on device")
        orig_chmod(path, mode)

    monkeypatch.setattr(os, "chmod", fail_chmod)
    with (
        _client(_valid_archive()) as client,
        pytest.raises(_push.PushRefused, match="No space left on device"),
    ):
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert list(tmp_path.iterdir()) == []


def test_pull_archive_streams_raw_bytes_past_content_encoding_gzip(
    tmp_path: Path,
) -> None:
    """Streaming download requests identity encoding and uses iter_raw()."""
    payload = _valid_archive()

    class _RawStream(httpx.SyncByteStream):
        """Yield raw `.tar.gz` bytes without pre-buffering into `_content`."""

        def __iter__(self):
            """Yield the archive in two chunks."""
            mid = len(payload) // 2
            yield payload[:mid]
            yield payload[mid:]

    def handler(request: httpx.Request) -> httpx.Response:
        """Assert identity encoding header and return a gzip-encoded stream."""
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(
            200,
            stream=_RawStream(),
            headers={
                "content-type": "application/gzip",
                "content-encoding": "gzip",
            },
        )

    dest = tmp_path / "widget"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert (dest / "assets" / "binary.dat").read_bytes() == b"\x00\xff\x80\x01"


def test_publish_no_clobber_uses_os_rename_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows publish calls os.rename without pre-creating dest and maps exists."""
    src = tmp_path / "src"
    src.mkdir()
    dest = tmp_path / "dest"
    calls: list[tuple[Path, Path]] = []

    def fake_rename(source: Path, target: Path) -> None:
        """Record rename call and raise FileExistsError when target exists."""
        calls.append((source, target))
        if os.path.lexists(target):
            raise FileExistsError(target)

    monkeypatch.setattr(_task_archive, "_is_windows", lambda: True)
    monkeypatch.setattr(os, "rename", fake_rename)
    _task_archive._publish_no_clobber(src, dest, dest)
    assert calls == [(src, dest)]

    dest.mkdir()
    with pytest.raises(_push.PushRefused, match="exists"):
        _task_archive._publish_no_clobber(src, dest, dest)


def test_pull_archive_allows_exact_repeated_directory_ancestors(
    tmp_path: Path,
) -> None:
    """Multiple files sharing the exact same ancestor spelling extract cleanly."""
    payload = _valid_archive(
        [
            ("shared/one.txt", b"1", tarfile.REGTYPE, 0o644, ""),
            ("shared", b"", tarfile.DIRTYPE, 0o755, ""),
            ("shared/two.txt", b"2", tarfile.REGTYPE, 0o644, ""),
        ]
    )
    dest = tmp_path / "widget"
    with _client(payload) as client:
        _task_archive.pull_archive(
            LOGIN, client, TASK_ID, dest, expected_task_name="acme/widget"
        )
    assert (dest / "shared" / "one.txt").read_bytes() == b"1"
    assert (dest / "shared" / "two.txt").read_bytes() == b"2"
