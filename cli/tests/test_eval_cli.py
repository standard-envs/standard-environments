"""Tests for saved eval artifact commands."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import random
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _eval, _push
from ge_cli.main import app

LOGIN_KEY = "ge-sk-0123456789ab." + "s" * 32
SECTIONS = ("eval-plans", "edd", "state-packs", "eval-builds")


def _sha(body: bytes) -> str:
    """SHA-256 hex of *body*."""
    return hashlib.sha256(body).hexdigest()


def _entry(content: bytes, *, executable: bool = False) -> dict:
    """One manifest file record."""
    record = {"sha256": _sha(content), "bytes": len(content)}
    if executable:
        record["executable"] = True
    return record


def _tar_gz(files: list[tuple[str, bytes, int]]) -> bytes:
    """Gzip PAX tar of `(path, body, mode)` regular files."""
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive,
    ):
        for path, body, mode in files:
            info = tarfile.TarInfo(path)
            info.type = tarfile.REGTYPE
            info.mode = mode
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _artifact(section: str, files: dict[str, bytes]) -> tuple[dict, bytes]:
    """Manifest and matching archive, top-level JSON included."""
    top = "state-pack.json" if section == "state-packs" else "artifact.json"
    payload = {"section": section, "id": "art-1", "revision": "rev-9"}
    top_body = json.dumps(payload).encode()
    declared = {top: top_body, **files}
    manifest: dict = {
        "section": section,
        "id": "art-1",
        "name": "Alpha",
        "revision": "rev-9",
        "updated_at": "2026-12-31T00:00:00Z",
        "file_count": len(declared),
        "total_bytes": sum(len(b) for b in declared.values()),
    }
    modes, entries = {}, {}
    for path, content in declared.items():
        executable = path.endswith(".sh")
        entries[path] = _entry(content, executable=executable)
        modes[path] = 0o755 if executable else 0o644
    if section == "state-packs":
        manifest["files"] = {p: entries[p] for p in entries if p != "scenario/run.sh"}
        manifest["scenario_files"] = {
            p: entries[p] for p in entries if p.startswith("scenario/")
        }
    else:
        manifest["files"] = {p: entries[p] for p in entries if p != top}
    archive = _tar_gz([(p, b, modes[p]) for p, b in declared.items()])
    return manifest, archive


class _Server:
    """A local server answering refinement routes, able to drop mid-body."""

    def __init__(self, routes: dict[str, tuple[int, bytes]]) -> None:
        """Start serving *routes* on an ephemeral port."""
        owner = self

        class Handler(BaseHTTPRequestHandler):
            """Route table handler."""

            def do_GET(self) -> None:  # noqa: N802
                """Answer one GET."""
                path = self.path.split("?", 1)[0]
                status, body = owner.routes.get(path, (404, b'{"detail":"missing"}'))
                if status == 0:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body) + 1000))
                    self.end_headers()
                    self.wfile.write(body[:8])
                    return
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: object) -> None:
                """Stay quiet."""

        self.routes = routes
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        """Stop the server and release its socket."""
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(scope="module")
def _server():
    """One local server for the module, shut down when it ends."""
    server = _Server({})
    yield server
    server.close()


_SHARED: dict[str, _Server] = {}


def _serve(
    monkeypatch: pytest.MonkeyPatch, routes: dict[str, tuple[int, bytes]]
) -> None:
    """Point the stored login at the shared server and load *routes*."""
    server = _SHARED["server"]
    server.routes = routes
    login = _push.Login(url=server.url, key=LOGIN_KEY)
    monkeypatch.setattr(_push, "load_login", lambda: login)


@pytest.fixture(autouse=True)
def _bind(_server: _Server):
    """Give `_serve` the module's server for this test."""
    _SHARED["server"] = _server


@pytest.fixture
def signed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A temp working directory for the pull."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _routes(section: str, files: dict[str, bytes]) -> dict[str, tuple[int, bytes]]:
    """Manifest and archive routes for one artifact."""
    manifest, archive = _artifact(section, files)
    base = f"/refinement/eval-artifacts/{section}/art-1"
    body = json.dumps(manifest).encode()
    return {base: (200, body), f"{base}/archive": (200, archive)}


def test_pull_eval_plan_verifies_hashes(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan archive extracts byte for byte after its hashes match."""
    body = b"plan text"
    manifest, archive = _artifact("eval-plans", {"plan.md": body})
    base = "/refinement/eval-artifacts/eval-plans/art-1"
    _serve(
        monkeypatch,
        {base: (200, json.dumps(manifest).encode()), f"{base}/archive": (200, archive)},
    )
    result = CliRunner().invoke(app, ["eval", "pull", "eval-plans", "art-1"])
    assert result.exit_code == 0, result.output
    assert (signed / "eval-plans-art-1" / "plan.md").read_bytes() == body


@pytest.mark.parametrize("section", SECTIONS)
def test_each_section_round_trips(
    signed: Path, monkeypatch: pytest.MonkeyPatch, section: str
) -> None:
    """Every section extracts its declared files, including a binary."""
    binary = b"\x00\xff\x80"
    files = {"notes/bin.dat": binary}
    if section == "state-packs":
        files["scenario/run.sh"] = b"#!/bin/sh\n"
    _serve(monkeypatch, _routes(section, files))
    result = CliRunner().invoke(app, ["eval", "pull", section, "art-1"])
    assert result.exit_code == 0, result.output
    out = signed / f"{section}-art-1"
    assert (out / "notes/bin.dat").read_bytes() == binary
    if section == "state-packs":
        assert (out / "scenario/run.sh").stat().st_mode & 0o777 == 0o755


def test_lists_and_pulls_pinned_state_items(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """List the manual section and verify a fixture at its requested revision."""
    revision = "a" * 64
    path = "items/fixtures.csv"
    data = b"id,kind\n1,example\n"
    manifest = {
        "schema_version": 1,
        "section": "state-items",
        "id": "art-1",
        "name": "Alpha",
        "description": "",
        "revision": revision,
        "privacy": {"redacted": True},
        "source": {"kind": "manual_upload"},
        "files": {path: _entry(data)},
        "file_count": 1,
        "total_bytes": len(data),
        "created_at": "2026-12-31T00:00:00Z",
        "saved_at": "2026-12-31T00:00:00Z",
        "updated_at": "2026-12-31T00:00:00Z",
    }
    archive = _tar_gz(
        [("artifact.json", json.dumps(manifest).encode(), 0o644), (path, data, 0o644)]
    )
    root = "/refinement/eval-artifacts"
    base = f"{root}/state-items/art-1"
    responses = {
        f"{root}?section=state-items": httpx.Response(200, json={"items": [manifest]}),
        base: httpx.Response(200, json=manifest),
        f"{base}/archive?revision={revision}": httpx.Response(
            200, stream=httpx.ByteStream(archive)
        ),
    }

    def answer(call: httpx.Request) -> httpx.Response:
        """Serve the manifest and require the exact section and revision queries."""
        return responses.get(call.url.raw_path.decode(), httpx.Response(404))

    login = _push.Login(url="https://ge.test", key=LOGIN_KEY)
    monkeypatch.setattr(_push, "load_login", lambda: login)
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(answer))
    )
    runner = CliRunner()
    listing = runner.invoke(app, ["eval", "ls", "--section", "state-items"])
    assert listing.exit_code == 0, listing.output
    assert f"state-items  art-1  Alpha  {revision}" in listing.output
    result = runner.invoke(
        app, ["eval", "pull", "state-items", "art-1", "--revision", revision]
    )
    assert result.exit_code == 0, result.output
    out = signed / "state-items-art-1"
    assert (out / path).read_bytes() == data
    assert json.loads((out / "artifact.json").read_text())["revision"] == revision


def test_corrupt_hash_refuses(signed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file whose bytes differ from its declared hash is refused."""
    manifest, archive = _artifact("edd", {"board.md": b"ok"})
    manifest["files"]["board.md"]["sha256"] = "0" * 64
    base = "/refinement/eval-artifacts/edd/art-1"
    _serve(
        monkeypatch,
        {base: (200, json.dumps(manifest).encode()), f"{base}/archive": (200, archive)},
    )
    result = CliRunner().invoke(app, ["eval", "pull", "edd", "art-1"])
    assert result.exit_code == 2
    assert "hash mismatch" in result.output
    assert not (signed / "edd-art-1").exists()


def test_undeclared_entry_refuses(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file the manifest does not name is refused."""
    manifest, _archive_bytes = _artifact("eval-builds", {"task/a.txt": b"a"})
    top = json.dumps({"id": "art-1", "revision": "rev-9"}).encode()
    extra = _tar_gz(
        [
            ("artifact.json", top, 0o644),
            ("task/a.txt", b"a", 0o644),
            ("task/extra.txt", b"nope", 0o644),
        ]
    )
    base = "/refinement/eval-artifacts/eval-builds/art-1"
    _serve(
        monkeypatch,
        {base: (200, json.dumps(manifest).encode()), f"{base}/archive": (200, extra)},
    )
    result = CliRunner().invoke(app, ["eval", "pull", "eval-builds", "art-1"])
    assert result.exit_code == 2
    assert "undeclared" in result.output


def test_symlink_refuses(signed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A symlink entry is refused."""
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive,
    ):
        info = tarfile.TarInfo("escape")
        info.type = tarfile.SYMTYPE
        info.linkname = "../outside"
        archive.addfile(info)
    base = "/refinement/eval-artifacts/edd/art-1"
    manifest, _ = _artifact("edd", {})
    _serve(
        monkeypatch,
        {
            base: (200, json.dumps(manifest).encode()),
            f"{base}/archive": (200, buf.getvalue()),
        },
    )
    result = CliRunner().invoke(app, ["eval", "pull", "edd", "art-1"])
    assert result.exit_code == 2
    assert not (signed / "edd-art-1").exists()


def test_interrupted_transfer_cleans_up(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dropped transfer leaves no destination and no staging directory."""
    manifest, archive = _artifact("eval-plans", {"plan.md": b"x" * 1000})
    base = "/refinement/eval-artifacts/eval-plans/art-1"
    _serve(
        monkeypatch,
        {base: (200, json.dumps(manifest).encode()), f"{base}/archive": (0, archive)},
    )
    result = CliRunner().invoke(app, ["eval", "pull", "eval-plans", "art-1"])
    assert result.exit_code == 2
    assert not (signed / "eval-plans-art-1").exists()
    assert not list(signed.glob(".eval-plans-art-1.se-eval-*"))


def test_no_clobber(signed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An existing destination is refused and left untouched."""
    dest = signed / "keep"
    dest.mkdir()
    (dest / "mine.txt").write_text("kept")
    _serve(monkeypatch, _routes("eval-plans", {"plan.md": b"x"}))
    result = CliRunner().invoke(app, ["eval", "pull", "eval-plans", "art-1", str(dest)])
    assert result.exit_code == 2
    assert "already exists" in result.output
    assert (dest / "mine.txt").read_text() == "kept"


def test_revision_mismatch(signed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A revision other than the manifest's current one is refused."""
    _serve(monkeypatch, _routes("edd", {"board.md": b"b"}))
    result = CliRunner().invoke(
        app, ["eval", "pull", "edd", "art-1", "--revision", "old"]
    )
    assert result.exit_code == 2
    assert "does not match" in result.output
    assert not (signed / "edd-art-1").exists()


def test_corrupt_top_level_hash_refuses(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrong declared hash for the archive's own JSON is refused."""
    manifest, archive = _artifact("state-packs", {"scenario/run.sh": b"#!/bin/sh\n"})
    manifest["files"]["state-pack.json"]["sha256"] = "0" * 64
    base = "/refinement/eval-artifacts/state-packs/art-1"
    _serve(
        monkeypatch,
        {base: (200, json.dumps(manifest).encode()), f"{base}/archive": (200, archive)},
    )
    result = CliRunner().invoke(app, ["eval", "pull", "state-packs", "art-1"])
    assert result.exit_code == 2
    assert "hash mismatch" in result.output
    assert not (signed / "state-packs-art-1").exists()


def test_windows_skips_the_mode_check(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows the POSIX mode cannot be checked, so a pull still publishes."""
    monkeypatch.setattr("ge_cli._task_archive._is_windows", lambda: True)
    _serve(monkeypatch, _routes("eval-plans", {"plan.md": b"plan"}))
    result = CliRunner().invoke(app, ["eval", "pull", "eval-plans", "art-1"])
    assert result.exit_code == 0, result.output
    assert (signed / "eval-plans-art-1" / "plan.md").read_bytes() == b"plan"


def test_path_in_both_tables_refuses(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path named in both state-pack tables is refused."""
    manifest, archive = _artifact("state-packs", {"scenario/run.sh": b"#!/bin/sh\n"})
    manifest["files"]["scenario/run.sh"] = manifest["scenario_files"]["scenario/run.sh"]
    base = "/refinement/eval-artifacts/state-packs/art-1"
    _serve(
        monkeypatch,
        {base: (200, json.dumps(manifest).encode()), f"{base}/archive": (200, archive)},
    )
    result = CliRunner().invoke(app, ["eval", "pull", "state-packs", "art-1"])
    assert result.exit_code == 2
    assert "both file tables" in result.output
    assert not (signed / "state-packs-art-1").exists()


def test_malformed_manifest_refuses(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manifest whose tables are not objects exits 2, with nothing published."""
    manifest, archive = _artifact("state-packs", {"scenario/run.sh": b"#!/bin/sh\n"})
    manifest["files"] = ["not", "a", "map"]
    base = "/refinement/eval-artifacts/state-packs/art-1"
    _serve(
        monkeypatch,
        {base: (200, json.dumps(manifest).encode()), f"{base}/archive": (200, archive)},
    )
    result = CliRunner().invoke(app, ["eval", "pull", "state-packs", "art-1"])
    assert result.exit_code == 2
    assert "error:" in result.output
    assert not (signed / "state-packs-art-1").exists()


def test_bad_section_and_id(signed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A section or id that cannot go in a URL is refused before any request."""
    result = CliRunner().invoke(app, ["eval", "pull", "nope", "art-1"])
    assert result.exit_code == 2
    result = CliRunner().invoke(app, ["eval", "pull", "edd", "Art-1"])
    assert result.exit_code == 2
    assert "invalid artifact id" in result.output
    result = CliRunner().invoke(app, ["eval", "pull", "edd", ".."])
    assert result.exit_code == 2
    assert "invalid artifact id" in result.output
    result = CliRunner().invoke(app, ["eval", "pull", "edd", "a/b"])
    assert result.exit_code == 2
    assert "invalid artifact id" in result.output


@pytest.mark.parametrize("artifact", ["v1.0", "a..b", "a" * 97])
def test_url_safe_ids_are_accepted(
    signed: Path, monkeypatch: pytest.MonkeyPatch, artifact: str
) -> None:
    """A lowercase id of URL-safe characters is accepted, dots and length included."""
    manifest, _ = _artifact("edd", {"board.md": b"b"})
    manifest["id"] = artifact
    top = json.dumps({"id": artifact, "revision": "rev-9"}).encode()
    archive = _tar_gz([("artifact.json", top, 0o644), ("board.md", b"b", 0o644)])
    body = json.dumps(manifest).encode()
    base = f"/refinement/eval-artifacts/edd/{artifact}"
    _serve(monkeypatch, {base: (200, body), f"{base}/archive": (200, archive)})
    result = CliRunner().invoke(app, ["eval", "pull", "edd", artifact])
    assert result.exit_code == 0, result.output
    assert (signed / f"edd-{artifact}" / "board.md").read_bytes() == b"b"


def test_manifest_error_keeps_its_detail(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-200 manifest response is reported as the server's refusal."""
    missing = {"/refinement/eval-artifacts/edd/art-1": (404, b'{"detail":"no"}')}
    _serve(monkeypatch, missing)
    result = CliRunner().invoke(app, ["eval", "pull", "edd", "art-1"])
    assert result.exit_code == 2
    assert "refused" in result.output
    assert "unreadable" not in result.output


def test_empty_file_table_refuses(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file table that is a list is refused, not read as empty."""
    manifest, archive = _artifact("eval-plans", {})
    manifest["files"] = []
    base = "/refinement/eval-artifacts/eval-plans/art-1"
    _serve(
        monkeypatch,
        {base: (200, json.dumps(manifest).encode()), f"{base}/archive": (200, archive)},
    )
    result = CliRunner().invoke(app, ["eval", "pull", "eval-plans", "art-1"])
    assert result.exit_code == 2
    assert "unreadable" in result.output
    assert not (signed / "eval-plans-art-1").exists()


def test_ls_lists_items(signed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`se eval ls` prints the saved artifacts."""
    page = {
        "items": [
            {
                "section": "edd",
                "id": "art-1",
                "name": "Alpha",
                "revision": "rev-9",
                "file_count": 2,
                "total_bytes": 40,
                "updated_at": "2026-12-31T00:00:00Z",
            }
        ]
    }
    body = json.dumps(page).encode()
    _serve(monkeypatch, {"/refinement/eval-artifacts": (200, body)})
    result = CliRunner().invoke(app, ["eval", "ls"])
    assert result.exit_code == 0, result.output
    assert "edd  art-1  Alpha  rev-9  2 files  40 bytes" in result.output


def test_ls_refuses_a_malformed_list(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A list payload that is not objects exits 2."""
    _serve(monkeypatch, {"/refinement/eval-artifacts": (200, b'{"items": ["x"]}')})
    result = CliRunner().invoke(app, ["eval", "ls"])
    assert result.exit_code == 2
    assert "unreadable" in result.output


def test_ls_strips_control_characters(
    signed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control characters in a server-supplied name are not printed."""
    page = {
        "items": [
            {
                "section": "edd",
                "id": "art-1",
                "name": "Alpha\x1b[31m",
                "revision": "rev-9",
                "file_count": 1,
                "total_bytes": 4,
                "updated_at": "2026-12-31T00:00:00Z",
            }
        ]
    }
    body = json.dumps(page).encode()
    _serve(monkeypatch, {"/refinement/eval-artifacts": (200, body)})
    result = CliRunner().invoke(app, ["eval", "ls"])
    assert result.exit_code == 0, result.output
    assert "Alpha" in result.output
    assert "\x1b" not in result.output


def test_task_pull_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`se task pull` still resolves through the task archive path."""
    seen: list[str] = []

    def fake_pull(*args: object, **kwargs: object) -> object:
        """Record the call and return a stand-in result."""
        seen.append("called")

        class Result:
            qualified_name = "acme/widget"
            version = 1
            task_id = "tid"
            destination = tmp_path
            owned = True

        return Result()

    login = _push.Login(url="https://ge.test/api/ge", key=LOGIN_KEY)
    monkeypatch.setattr(_push, "load_login", lambda: login)
    monkeypatch.setattr("ge_cli._task_io.pull_task", fake_pull)
    result = CliRunner().invoke(app, ["task", "pull", "acme/widget"])
    assert result.exit_code == 0, result.output
    assert seen == ["called"]
    assert "Pulled acme/widget v1" in result.output


@pytest.fixture
def exported(signed: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Write an export with binary history and an executable scenario."""
    _serve(monkeypatch, {})
    folder = signed / "demo.v1"
    initial = {
        "board.json": b"{}",
        "initial-state.json": b"{}",
        "history.pack": b"\x00\xff",
        "shallow": b"",
    }
    scenario = {
        "start.sh": b"#!/bin/sh\n",
        "run.py": b"#!/usr/bin/python3\n",
        "data.json": b"{}",
    }
    manifest: dict = {
        "id": folder.name,
        "schema_version": 1,
        "privacy": {"sanitized": True},
    }
    for table, parent, files in [
        ("files", "initial_state", initial),
        ("scenario_files", "scenario", scenario),
    ]:
        (folder / parent).mkdir(parents=True)
        manifest[table] = {}
        for name, body in files.items():
            rel = f"{parent}/{name}"
            (folder / rel).write_bytes(body)
            manifest[table][rel] = _entry(body)
    (folder / "scenario/start.sh").chmod(0o444)
    (folder / "scenario/run.py").chmod(0o755)
    (folder / "state-pack.json").write_text(json.dumps(manifest))
    return folder


PUSH = ["eval", "push", "state-packs"]


def test_push_pack_retries_the_same_archive(
    exported: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry reuses the UUID and bytes. A new invocation gets a new UUID."""
    calls: list[httpx.Request] = []
    receipt = {"id": "demo.v1", "section": "state-packs", "revision": "a" * 64}

    def save(request: httpx.Request) -> httpx.Response:
        """Lose the first receipt."""
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadError("connection lost")
        return httpx.Response(200, json=receipt)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(save))
    )
    result = CliRunner().invoke(app, [*PUSH, str(exported)])
    assert result.exit_code == 0, result.output
    pull = f"se eval pull state-packs demo.v1 --revision {receipt['revision']}"
    assert pull in result.stdout
    moved = exported.rename("local-copy")
    result = CliRunner().invoke(app, [*PUSH, str(moved), "--id", "demo.v1", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {**receipt, "pull": pull}
    first, retry, again = calls
    assert first.method == "POST"
    assert first.url.path == "/refinement/eval-artifacts/state-packs/demo.v1/save"
    assert first.headers["authorization"] == f"Bearer {LOGIN_KEY}"
    assert first.headers["content-type"] == "application/gzip"
    assert UUID(first.url.params["request_id"]).version == 4
    assert first.url == retry.url
    assert again.url.params["request_id"] != first.url.params["request_id"]
    assert first.content == retry.content == again.content
    with tarfile.open(fileobj=io.BytesIO(first.content), mode="r:gz") as archive:
        assert sorted(archive.getnames()) == sorted(
            path.relative_to(moved).as_posix()
            for path in moved.rglob("*")
            if path.is_file()
        )
        for member in archive:
            assert member.isfile()
            source = archive.extractfile(member)
            assert source and source.read() == (moved / member.name).read_bytes()
            assert member.mode == (
                0o755
                if member.name in {"scenario/start.sh", "scenario/run.py"}
                else 0o644
            )


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("privacy", "sanitized"),
        ("id", "id"),
        ("symlink", "link"),
        ("extra", "undeclared"),
        ("missing", "missing"),
        ("digest", "hash"),
        ("bytes", "size"),
        ("traversal", "unsafe"),
        ("duplicate", "duplicate"),
        ("alias", "duplicate"),
        ("oversize", "16 MiB"),
        ("padding", "32 MiB"),
    ],
)
def test_push_pack_refuses_before_upload(
    exported: Path, monkeypatch: pytest.MonkeyPatch, problem: str, message: str
) -> None:
    """Fail locally on a pack that cannot safely be sent."""
    monkeypatch.setattr(_push, "client", lambda: pytest.fail("started upload"))
    top = exported / "state-pack.json"
    doc = json.loads(top.read_bytes())
    name = "initial_state/history.pack"
    path = exported / name
    if problem == "privacy":
        doc["privacy"]["sanitized"] = 1
    elif problem == "id":
        doc["id"] = "other"
    elif problem == "symlink":
        path.unlink()
        path.symlink_to("shallow")
    elif problem == "extra":
        (exported / "scenario/secret").write_text("private")
    elif problem == "missing":
        path.unlink()
    elif problem == "digest":
        path.write_bytes(b"xx")
    elif problem == "bytes":
        doc["files"][name]["bytes"] = 3
    elif problem == "traversal":
        doc["files"]["initial_state/../history.pack"] = doc["files"].pop(name)
    elif problem == "alias":
        doc["files"]["initial_state/History.pack"] = doc["files"][name]
    elif problem == "padding":
        body = bytes(32 * 1024**2 - 2048)
        path.write_bytes(body)
        doc["files"][name] = _entry(body)
    elif problem == "oversize":
        body = random.Random(13).randbytes(16 * 1024**2)
        path.write_bytes(body)
        doc["files"][name] = _entry(body)
    raw = json.dumps(doc)
    if problem == "duplicate":
        raw = '{"privacy": {},' + raw[1:]
    top.write_text(raw)
    result = CliRunner().invoke(app, [*PUSH, str(exported)])
    assert result.exit_code == 2, result.output
    assert message in result.output


def test_push_pack_rejects_link_swapped_during_packaging(
    exported: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recheck the file at open even if its replacement has the same digest."""
    parse = _eval._pack_manifest

    def swap(raw: bytes, pack_id: str) -> dict[str, dict]:
        """Replace an inventoried file while the manifest is being parsed."""
        path = exported / "initial_state/history.pack"
        path.rename(exported.parent / "outside")
        path.symlink_to(exported.parent / "outside")
        return parse(raw, pack_id)

    monkeypatch.setattr(_eval, "_pack_manifest", swap)
    monkeypatch.setattr(_push, "client", lambda: pytest.fail("started upload"))
    result = CliRunner().invoke(app, [*PUSH, str(exported)])
    assert result.exit_code == 2, result.output
    assert "link" in result.output


@pytest.mark.parametrize(
    ("code", "message"),
    [(409, "request_conflict"), (200, "invalid State Pack receipt")],
)
def test_push_pack_refuses_conflict_or_wrong_receipt(
    exported: Path, monkeypatch: pytest.MonkeyPatch, code: int, message: str
) -> None:
    """A conflict or another pack's revision cannot produce a pull command."""

    def answer(request: httpx.Request) -> httpx.Response:
        """Return a refusal or a receipt for a different pack."""
        if code == 409:
            return httpx.Response(code, json={"detail": "request_conflict"})
        return httpx.Response(
            code, json={"id": "other", "section": "state-packs", "revision": "a" * 64}
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(answer))
    )
    result = CliRunner().invoke(app, [*PUSH, str(exported)])
    assert result.exit_code == 2, result.output
    assert message in result.output
    assert "se eval pull" not in result.output
