"""`se sandbox files`: list and download what a sandbox saved."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_type_hints

import httpx
import pytest
from test_sandbox import FIRST, _sandbox_row, sandbox_env  # noqa: F401
from typer.testing import CliRunner, Result

from ge_cli import _push, _sandbox_files
from ge_cli.main import app

OTHER = "22222222-2222-4222-8222-222222222222"
STORE = "storage.example"
pytestmark = pytest.mark.usefixtures("sandbox_env")


def _ended(**given: Any) -> dict[str, Any]:
    """An ended sandbox's row."""
    fields = {"state": "ended", "ended_at": datetime(2026, 12, 24, tzinfo=UTC), **given}
    return _sandbox_row(**fields)


class _Server:
    """The sandbox routes, and storage that takes no login, behind one transport."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        files: dict[str, bytes] | None = None,
        *,
        rows: list[dict[str, Any]] | None = None,
        missing: tuple[str, ...] = (),
        refusal: tuple[int, str] | None = None,
    ) -> None:
        """Serve *files* of *rows*; `store` may answer a storage GET its own way."""
        self.files = files or {}
        self.rows = [_ended()] if rows is None else rows
        self.missing = list(missing)
        self.refusal = refusal
        self.lists: list[dict[str, bytes]] = [self.files]
        self.store: dict[tuple[str, int], httpx.Response | Exception] = {}
        self.asked: list[str] = []
        self.authed: list[str] = []
        self.paths: list[str] = []
        self.listed = 0
        self.relative = False
        self.refusal_on_download: tuple[int, str] | None = None
        self.on_store: Any = None
        transport = httpx.MockTransport(self.answer)
        monkeypatch.setattr(
            _push,
            "client",
            lambda: httpx.Client(transport=transport, base_url="https://cli.test"),
        )

    def answer(self, request: httpx.Request) -> httpx.Response:
        """An API route, or one signed address."""
        path = request.url.path
        if self.on_store and request.url.host == STORE:
            self.on_store()
        if request.url.host == STORE:
            assert "Authorization" not in request.headers
            assert request.headers["Accept-Encoding"] == "identity"
            name, listing = path[1:], int(request.url.params["listing"])
            self.asked.append(f"{name}@{listing}")
            given = self.store.get((name, listing))
            if isinstance(given, Exception):
                raise given
            if given is not None:
                return given
            return httpx.Response(200, content=_chunks(self.files[name]))
        assert request.headers["Authorization"] == "Bearer key"
        if path.endswith("/files/download"):
            assert path.startswith("/api/ge/sandboxes/")
            name = request.url.params["name"]
            self.authed.append(name)
            if self.refusal_on_download:
                return httpx.Response(
                    self.refusal_on_download[0],
                    json={"detail": self.refusal_on_download[1]},
                )
            return httpx.Response(200, content=_chunks(self.files[name]))
        path = path.removeprefix("/api/ge")
        self.paths.append(path)
        if path == "/sandboxes":
            ended = "ended" in request.url.params
            rows = [r for r in self.rows if ended or r["ended_at"] is None]
            return httpx.Response(200, json=rows)
        assert path.endswith("/files")
        if self.refusal:
            return httpx.Response(self.refusal[0], json={"detail": self.refusal[1]})
        names = self.lists[min(self.listed, len(self.lists) - 1)]
        self.listed += 1
        return httpx.Response(200, json=self.listing(names, self.listed))

    def listing(self, names: dict[str, bytes], turn: int) -> dict[str, Any]:
        """The files answer, its addresses marked with the turn they were given."""
        files = [
            {
                "name": name,
                "size": len(data),
                "url": (
                    f"/sandboxes/{FIRST}/files/download?name={name}"
                    if self.relative
                    else f"https://{STORE}/{name}?listing={turn}&sig=SECRET"
                ),
            }
            for name, data in names.items()
        ]
        return {"files": files, "missing": self.missing}


def _chunks(data: bytes) -> Iterator[bytes]:
    """A body that is read only as it is streamed."""
    yield data


def _files(*args: str) -> Result:
    """Run `se sandbox files`."""
    return CliRunner().invoke(app, ["sandbox", "files", *args])


def _tree(folder: Path) -> dict[str, bytes]:
    """Every file under *folder* by its relative name."""
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }


def test_download_writes_each_listed_file_without_the_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Whole names become paths under DIR, `.git` included; missing is said last."""
    saved = {
        "files/a.txt": b"alpha",
        "folders/out.tar": b"tar bytes",
        "files/repo/.git/config": b"[core]",
    }
    _Server(monkeypatch, saved, missing=("logs",))
    out = tmp_path / "new" / "out"
    res = _files("my-team", "--download", str(out))
    assert res.exit_code == 0, res.output
    assert _tree(out) == saved
    assert res.stdout == (
        f"Downloaded 3 files to {out}.\nNot found when saving:\n  logs\n"
    )
    assert res.stderr.splitlines() == [f"downloaded {name}" for name in saved]
    assert "SECRET" not in res.output


def test_a_downloaded_file_gets_the_usual_permissions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The umask decides who reads it, as for any new file; it is not owner-only."""
    _Server(monkeypatch, {"files/a.txt": b"alpha"})
    out = tmp_path / "out"
    before = os.umask(0o022)
    try:
        res = _files("my-team", "--download", str(out))
    finally:
        os.umask(before)
    assert res.exit_code == 0, res.output
    assert (out / "files/a.txt").stat().st_mode & 0o777 == 0o644


def test_list_shows_whole_names_and_sizes_and_json_is_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NAME is the path a download makes; SIZE reads as the page shows it."""
    saved = {"files/a.txt": b"x" * 5, "unpushed.tar": b"x" * 12_000}
    server = _Server(monkeypatch, saved, missing=("logs",))
    res = _files("my-team")
    assert res.exit_code == 0, res.output
    assert res.stdout == (
        "NAME          SIZE\n"
        "files/a.txt   5 B\n"
        "unpushed.tar  12 KB\n"
        "Not found when saving:\n  logs\n"
    )
    assert server.asked == []
    res = _files("my-team", "--json")
    assert json.loads(res.stdout) == server.listing(saved, 2)
    # Those addresses are secrets, so the option's own help has to say they print.
    as_json = get_type_hints(_sandbox_files.files, include_extras=True)["as_json"]
    assert "download link" in as_json.__metadata__[0].help


@pytest.mark.parametrize(
    ("row", "said", "code"),
    [
        (_ended(), "No saved files.", 0),
        (_ended(error="Files were not saved."), "Files were not saved.", 1),
        (
            _sandbox_row(state="saving"),
            "No saved files yet: my-team is still saving.",
            1,
        ),
        (
            _sandbox_row(state="saving", error="The upload failed."),
            "The upload failed.",
            1,
        ),
    ],
)
def test_an_empty_list_never_hides_a_failed_save(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    row: dict[str, Any],
    said: str,
    code: int,
) -> None:
    """By id too, the row's own sentence is what is said; a download that failed or
    is still saving exits 1 with nothing, and a listing of it does not."""
    _Server(monkeypatch, rows=[row])
    res = _files(FIRST)
    assert (res.exit_code, res.stdout) == (0, f"{said}\n")
    res = _files(FIRST, "--download", str(tmp_path / "out"))
    assert (res.exit_code, res.stdout) == (code, f"{said}\n")
    res = _files(FIRST, "--download", str(tmp_path / "out"), "--json")
    assert res.exit_code == code
    assert json.loads(res.stdout)["downloaded"] == []
    assert (said in res.stderr) == bool(code)


def test_a_saving_sandbox_with_listed_files_downloads_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A save can be listed before its row ends, and that download exits 0."""
    _Server(monkeypatch, {"files/a": b"a"}, rows=[_sandbox_row(state="saving")])
    res = _files("my-team", "--download", str(tmp_path / "out"))
    assert res.exit_code == 0, res.output
    assert _tree(tmp_path / "out") == {"files/a": b"a"}


def test_a_refused_link_is_asked_for_again_once_per_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Later files use the new links; a second refusal and a deleted file fail."""
    saved = {"files/a": b"a", "files/b": b"b", "files/c": b"c", "files/d": b"d"}
    server = _Server(monkeypatch, saved)
    left = {name: saved[name] for name in ("files/a", "files/b", "files/c")}
    server.lists = [saved, left]
    server.store = {
        ("files/a", 1): httpx.Response(400, text="<Code>ExpiredToken</Code>"),
        ("files/c", 2): httpx.Response(403),
        ("files/c", 3): httpx.Response(403),
    }
    out = tmp_path / "out"
    res = _files("my-team", "--download", str(out), "--json")
    assert res.exit_code == 1, res.output
    assert server.asked == [
        "files/a@1",
        "files/a@2",
        "files/b@2",
        "files/c@2",
        "files/c@3",
    ]
    assert json.loads(res.stdout) == {
        "dir": str(out),
        "downloaded": ["files/a", "files/b"],
        "failed": [
            {"name": "files/c", "error": "storage answered HTTP 403"},
            {"name": "files/d", "error": "it is no longer saved"},
        ],
        "missing": [],
    }
    assert "error: files/c: storage answered HTTP 403" in res.stderr
    assert "SECRET" not in res.output


def test_a_failed_file_leaves_no_part_and_the_rest_are_still_tried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The old copy stays when its new one is short; the address is never said."""
    saved = {"files/short": b"ten bytes!", "files/cut": b"c", "files/ok": b"new"}
    server = _Server(monkeypatch, saved)
    address = f"https://{STORE}/files/cut?sig=SECRET"
    server.store = {
        ("files/short", 1): httpx.Response(200, content=_chunks(b"ten")),
        ("files/cut", 1): httpx.ConnectError(f"cannot reach {address}"),
    }
    out = tmp_path / "out"
    (out / "files").mkdir(parents=True)
    (out / "files" / "short").write_bytes(b"old")
    (out / "files" / "ok").write_bytes(b"old")
    res = _files("my-team", "--download", str(out))
    assert res.exit_code == 1, res.output
    assert _tree(out) == {"files/short": b"old", "files/ok": b"new"}
    assert "files/short: got 3 of 10 bytes" in res.stderr
    assert "files/cut: the connection failed (ConnectError)" in res.stderr
    assert res.stdout == f"Downloaded 1 of 3 files to {out}.\n"
    assert "SECRET" not in res.output


def test_two_names_for_one_file_keep_the_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A linked folder stands in for a disk that ignores case, on any disk."""
    saved = {"files/x": b"first", "other/x": b"second", "files/x/y": b"under a file"}
    _Server(monkeypatch, saved)
    out = tmp_path / "out"
    (out / "files").mkdir(parents=True)
    (out / "other").symlink_to(out / "files")
    res = _files("my-team", "--download", str(out))
    assert res.exit_code == 1, res.output
    assert (out / "files" / "x").read_bytes() == b"first"
    assert (
        "other/x: this disk holds it and files/x as one file; not written" in res.stderr
    )
    assert f"files/x/y: cannot write {out / 'files/x/y'}: " in res.stderr
    assert res.stdout == f"Downloaded 1 of 3 files to {out}.\n"


def test_a_link_that_leads_out_of_dir_carries_no_file_with_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The files under it fail; a link that stays inside DIR, or is DIR, is used."""
    out, outside = tmp_path / "out", tmp_path / "outside"
    (out / "real").mkdir(parents=True)
    outside.mkdir()
    (outside / "a").write_bytes(b"mine")
    (out / "files").symlink_to(outside)
    (out / "folders").symlink_to(out / "real")
    (tmp_path / "via").symlink_to(out)
    _Server(monkeypatch, {"files/a": b"1", "files/sub/b": b"2", "folders/c": b"3"})
    res = _files("my-team", "--download", str(tmp_path / "via"), "--json")
    assert res.exit_code == 1, res.output
    assert _tree(outside) == {"a": b"mine"} and not (outside / "sub").exists()
    assert (out / "real/c").read_bytes() == b"3"
    via = tmp_path / "via"
    why = f"{via / 'files'} is a link that leads out of {via}; not written"
    assert json.loads(res.stdout)["failed"] == [
        {"name": "files/a", "error": why},
        {"name": "files/sub/b", "error": why},
    ]


def test_a_link_where_a_file_goes_is_replaced_not_written_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The saved file takes the link's place; what the link named keeps its bytes."""
    out, mine = tmp_path / "out", tmp_path / "mine"
    (out / "files").mkdir(parents=True)
    mine.write_bytes(b"mine")
    (out / "files/a").symlink_to(mine)
    _Server(monkeypatch, {"files/a": b"saved"})
    res = _files("my-team", "--download", str(out))
    assert res.exit_code == 0, res.output
    assert mine.read_bytes() == b"mine"
    assert not (out / "files/a").is_symlink()
    assert (out / "files/a").read_bytes() == b"saved"


@pytest.mark.parametrize("name", ["/etc/x", "files/../../x", "files\\..\\x", "C:/x"])
def test_an_unsafe_name_stops_the_download_before_anything_is_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    """The good file listed first is not written either."""
    server = _Server(monkeypatch, {"files/good": b"g", name: b"bad"})
    out = tmp_path / "out"
    res = _files("my-team", "--download", str(out))
    assert res.exit_code == 2, res.output
    assert f"unsafe file name '{name}'; nothing was downloaded" in res.stderr
    assert (server.asked, out.exists()) == ([], False)


@pytest.mark.parametrize(
    ("target", "refusal", "said"),
    [
        ("my-team", (404, "Not Found"), "This server is too old for this command."),
        ("my-team", (404, "no such sandbox"), "no such sandbox"),
        (
            "my-team",
            (409, "Saved files are available once saving starts."),
            "Saved files are available once saving starts. For an ended sandbox of "
            "this name, use its id from `se sandbox ls --ended`.",
        ),
        (
            FIRST,
            (409, "Saved files are available once saving starts."),
            "Saved files are available once saving starts.",
        ),
        (
            "my-team",
            (503, "Saved files are temporarily unavailable. Try again."),
            "Saved files are temporarily unavailable. Try again.",
        ),
    ],
)
def test_a_refused_list_prints_the_servers_words(
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    refusal: tuple[int, str],
    said: str,
) -> None:
    """Each ends with exit 2 and one line."""
    _Server(monkeypatch, rows=[_sandbox_row()], refusal=refusal)
    res = _files(target)
    assert (res.exit_code, res.stderr) == (2, f"error: {said}\n")


def test_a_relative_download_path_sends_the_login_and_a_refusal_is_not_refreshed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A relative address carries the login; 402 exits 3 and 403 exits 2."""
    server = _Server(monkeypatch, {"files/a": b"alpha"})
    server.relative = True
    out = tmp_path / "out"
    res = _files("my-team", "--download", str(out))
    assert res.exit_code == 0, res.output
    assert _tree(out) == {"files/a": b"alpha"}
    assert server.authed == ["files/a"]
    server.refusal_on_download = (402, "No prepaid credit left.")
    res = _files("my-team", "--download", str(tmp_path / "again"))
    assert res.exit_code == 3, res.output
    assert "No prepaid credit left." in res.stderr
    server.refusal_on_download = (403, "This account is suspended.")
    listed = server.listed
    res = _files("my-team", "--download", str(tmp_path / "third"))
    assert res.exit_code == 2, res.output
    assert "This account is suspended." in res.stderr
    assert server.listed == listed + 1


@pytest.mark.parametrize("status", [402, 403])
def test_a_refused_refresh_fails_that_file_and_the_rest_continue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    """A 402 or 403 while refreshing an expired link fails one file."""
    saved = {"files/a": b"a", "files/b": b"b"}
    server = _Server(monkeypatch, saved)
    server.store = {("files/a", 1): httpx.Response(400)}
    server.on_store = lambda: setattr(
        server, "refusal", (status, "The refresh was refused.")
    )
    res = _files("my-team", "--download", str(tmp_path / "out"))
    assert res.exit_code == 1, res.output
    assert "files/a: The refresh was refused." in res.stderr
    assert (tmp_path / "out" / "files/b").read_bytes() == b"b"


@pytest.mark.parametrize(
    "url", ["//evil.test/x", "/\\evil.test", "https://evil.test/x", "/../admin"]
)
def test_an_address_that_leaves_the_api_stays_anonymous(url: str) -> None:
    """A protocol-relative or absolute address is never fetched with the login."""
    login = _push.Login(url="https://se.example/api/ge", key="key")
    assert _sandbox_files._api_url(login, url) is None


def test_a_live_name_wins_and_two_ended_ones_are_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ended sandboxes are looked at only when no live one has the name."""
    server = _Server(
        monkeypatch,
        {"files/a": b"a"},
        rows=[_ended(sandbox_id=OTHER), _sandbox_row(state="saving")],
    )
    assert _files("My-Team").exit_code == 0
    assert server.paths == ["/sandboxes", f"/sandboxes/{FIRST}/files"]
    server.rows = [_ended(), _ended(sandbox_id=OTHER)]
    res = _files("my-team")
    assert res.exit_code == 2
    assert f"use an id: {FIRST} {OTHER}" in res.stderr
