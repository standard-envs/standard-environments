"""Tests for `se task ls` and `se task pull` CLI commands."""

from __future__ import annotations

import ast
import gzip
import io
import json
import stat
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli.main import app

runner = CliRunner()
URL = "https://ge.test/api/ge"
KEY = "ge-sk-0123456789ab." + "s" * 32
TASK_UUID = "eaa8e795-7d16-4670-99c9-a1c378b141aa"
OTHER_UUID = "11111111-2222-3333-4444-555555555555"


def _archive_bytes(name: str = "acme/demo") -> bytes:
    """Build a valid gzip tar archive with executable solve.sh and binary asset."""
    buf = io.BytesIO()
    files = {
        "task.toml": (
            f'schema_version = "1.4"\n[task]\nname = "{name}"\n'.encode(),
            0o644,
        ),
        "solution/solve.sh": (b"#!/bin/sh\necho ok\n", 0o755),
        "assets/data.bin": (b"\x00\x01\xff", 0o644),
    }
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w") as archive,
    ):
        for rel, (body, mode) in files.items():
            info = tarfile.TarInfo(rel)
            info.size = len(body)
            info.mode = mode
            archive.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _task_row(
    *,
    task_id: str = TASK_UUID,
    org: str = "acme",
    name: str = "demo",
    version: int = 2,
    visibility: str = "benchmark",
    provenance: str = "benchmark_reference",
    contributor_id: str = "other-user",
) -> dict[str, Any]:
    """Build a minimal `TaskRead`/`TaskDetail` payload matching the API schema."""
    return {
        "task_id": task_id,
        "org": org,
        "name": name,
        "version": version,
        "visibility": visibility,
        "provenance": provenance,
        "contributor_id": contributor_id,
    }


@pytest.fixture
def login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _push.Login:
    """Configure an isolated stored SE login."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    stored = _push.Login(url=URL, key=KEY)
    _push.save_login(stored)
    return stored


def test_task_pull_resolves_historical_version_and_prints_fork_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """Pulling a historical org/name version pages versions and hints fork."""
    requests: list[httpx.Request] = []
    archive = _archive_bytes("acme/demo")

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve identity, multi-page versions, task detail, and archive."""
        requests.append(request)
        assert request.headers["authorization"] == f"Bearer {KEY}"
        path = request.url.path
        if path.endswith("/identity/current"):
            return httpx.Response(200, json={"user_id": "caller-1"})
        if path.endswith("/tasks/acme/demo/versions"):
            offset = int(request.url.params.get("offset", 0))
            if offset == 0:
                return httpx.Response(
                    200,
                    json={
                        "items": [_task_row(task_id=OTHER_UUID, version=3)],
                        "total": 2,
                        "limit": 1,
                        "offset": 0,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [_task_row(task_id=TASK_UUID, version=2)],
                    "total": 2,
                    "limit": 1,
                    "offset": 1,
                },
            )
        if path.endswith(f"/tasks/{TASK_UUID}"):
            return httpx.Response(200, json=_task_row(task_id=TASK_UUID, version=2))
        if path.endswith(f"/tasks/{TASK_UUID}/archive"):
            return httpx.Response(200, stream=httpx.ByteStream(archive))
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    dest = tmp_path / "checkout"
    result = runner.invoke(
        app, ["task", "pull", "acme/demo", str(dest), "--version", "2"]
    )

    assert result.exit_code == 0, result.output
    assert "acme/demo" in result.output and "v2" in result.output
    assert TASK_UUID in result.output
    assert str(dest) in result.output
    assert f"https://ge.test/tasks/{TASK_UUID}" in result.output
    assert f"se task fork {TASK_UUID}" in result.output
    assert (dest / "assets" / "data.bin").read_bytes() == b"\x00\x01\xff"
    assert stat.S_IMODE((dest / "solution" / "solve.sh").stat().st_mode) == 0o755


def test_task_pull_by_uuid_skips_versions_and_uses_default_leaf_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """Pulling by UUID resolves detail directly and defaults to task leaf."""
    paths: list[str] = []
    archive = _archive_bytes("caller-1/my-task")

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve owned task detail and archive."""
        paths.append(request.url.path)
        if request.url.path.endswith("/identity/current"):
            return httpx.Response(200, json={"user_id": "caller-1"})
        if request.url.path.endswith(f"/tasks/{TASK_UUID}"):
            return httpx.Response(
                200,
                json=_task_row(
                    task_id=TASK_UUID,
                    org="caller-1",
                    name="my-task",
                    version=1,
                    visibility="private",
                    provenance="contributed",
                    contributor_id="caller-1",
                ),
            )
        if request.url.path.endswith(f"/tasks/{TASK_UUID}/archive"):
            return httpx.Response(200, stream=httpx.ByteStream(archive))
        raise AssertionError(f"unexpected path: {request.url.path}")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(app, ["task", "pull", TASK_UUID])

    assert result.exit_code == 0, result.output
    assert not any("/versions" in p for p in paths)
    assert (tmp_path / "my-task" / "task.toml").is_file()
    assert "fork it" not in result.output


def test_task_pull_refuses_uuid_with_version_and_bad_refs(
    monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """Combining a UUID with --version or passing a malformed ref fails before HTTP."""
    called: list[httpx.Request] = []

    def fail_handler(request: httpx.Request) -> httpx.Response:
        """Record any unexpected HTTP request."""
        called.append(request)
        return httpx.Response(500)

    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(transport=httpx.MockTransport(fail_handler)),
    )
    bad_uuid_ver = runner.invoke(app, ["task", "pull", TASK_UUID, "--version", "1"])
    assert bad_uuid_ver.exit_code == 2
    assert "--version" in bad_uuid_ver.output

    bad_ref = runner.invoke(app, ["task", "pull", "not-org-slash-name"])
    assert bad_ref.exit_code == 2
    assert called == []


@pytest.mark.parametrize("status", [401, 404, 409])
def test_task_pull_reports_api_errors_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: _push.Login, status: int
) -> None:
    """API 401/404/409 errors surface cleanly with non-zero exit and no traceback."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Return target status for task detail."""
        if request.url.path.endswith("/identity/current"):
            return httpx.Response(200, json={"user_id": "caller-1"})
        return httpx.Response(status, json={"detail": f"denied {status}"})

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(app, ["task", "pull", TASK_UUID, str(tmp_path / "out")])

    assert result.exit_code != 0
    assert f"denied {status}" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    ("scope", "expected_params"),
    [
        (None, {"limit": "50", "offset": "0"}),
        ("visible", {"limit": "50", "offset": "0"}),
        ("mine", {"contributor_id": "caller-1", "limit": "50", "offset": "0"}),
        ("benchmark", {"visibility": "benchmark", "limit": "50", "offset": "0"}),
    ],
)
def test_task_ls_scopes_and_pagination_hint(
    monkeypatch: pytest.MonkeyPatch,
    login: _push.Login,
    scope: str | None,
    expected_params: dict[str, str],
) -> None:
    """`se task ls` sends the scope filters, prints task rows, and shows next offset."""
    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve identity and one page of tasks."""
        if request.url.path.endswith("/identity/current"):
            return httpx.Response(200, json={"user_id": "caller-1"})
        assert request.url.path.endswith("/tasks")
        seen_params.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "items": [
                    _task_row(task_id=TASK_UUID, org="acme", name="demo", version=3)
                ],
                "total": 3,
                "limit": 50,
                "offset": 0,
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    argv = ["task", "ls"] + (["--scope", scope] if scope else [])
    result = runner.invoke(app, argv)

    assert result.exit_code == 0, result.output
    assert seen_params == [expected_params]
    assert "acme/demo" in result.output
    assert "v3" in result.output
    assert TASK_UUID in result.output
    assert "--offset 1" in result.output


def test_task_ls_json_and_query_and_help(
    monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """`se task ls --json --query ... --limit ... --offset ...` emits raw page JSON."""
    payload = {
        "items": [_task_row(task_id=TASK_UUID, org="acme", name="demo", version=1)],
        "total": 1,
        "limit": 10,
        "offset": 5,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        """Assert query and paging params."""
        assert dict(request.url.params) == {"q": "demo", "limit": "10", "offset": "5"}
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(
        app,
        ["task", "ls", "--query", "demo", "--limit", "10", "--offset", "5", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == payload

    for sub in (
        ["task", "--help"],
        ["task", "ls", "--help"],
        ["task", "pull", "--help"],
    ):
        help_res = runner.invoke(app, sub)
        assert help_res.exit_code == 0, help_res.output


def test_task_ls_pagination_hint_includes_query(
    monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """Pagination hint preserves `--query` when another page exists."""
    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={
                        "items": [_task_row(task_id=TASK_UUID, version=1)],
                        "total": 3,
                        "limit": 1,
                        "offset": 0,
                    },
                )
            )
        ),
    )
    hint = runner.invoke(app, ["task", "ls", "--query", "my task", "--limit", "1"])
    assert hint.exit_code == 0, hint.output
    assert "--query 'my task'" in hint.output
    assert "--offset 1" in hint.output


def test_task_ls_empty_and_invalid_scope(
    monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """Empty `se task ls` prints a clear message; invalid `--scope` exits 2."""
    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200, json={"items": [], "total": 0, "limit": 50, "offset": 0}
                )
            )
        ),
    )
    empty = runner.invoke(app, ["task", "ls"])
    assert empty.exit_code == 0, empty.output
    assert "No tasks found." in empty.output

    bad_scope = runner.invoke(app, ["task", "ls", "--scope", "invalid"])
    assert bad_scope.exit_code == 2

    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200, json={"items": [], "total": 5, "limit": 50, "offset": 50}
                )
            )
        ),
    )
    past_end = runner.invoke(app, ["task", "ls", "--offset", "50"])
    assert past_end.exit_code == 0, past_end.output
    assert "No tasks on this page (5 total)." in past_end.output


def test_task_pull_version_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """Missing historical `--version` exits cleanly with code 2."""

    def handler(_request: httpx.Request) -> httpx.Response:
        """Return only version 1 when version 99 is requested."""
        return httpx.Response(
            200,
            json={
                "items": [_task_row(task_id=TASK_UUID, version=1)],
                "total": 1,
                "limit": 100,
                "offset": 0,
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(
        app, ["task", "pull", "acme/demo", str(tmp_path / "out"), "--version", "99"]
    )
    assert result.exit_code == 2
    assert "version 99" in result.output


def test_task_ls_and_pull_handle_malformed_json_shapes_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """Missing fields or non-dict JSON payloads exit cleanly with code 2."""

    def ls_handler(_req: httpx.Request) -> httpx.Response:
        """Return an item missing required `provenance`."""
        return httpx.Response(200, json={"items": [{"task_id": TASK_UUID}], "total": 1})

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(ls_handler))
    )
    ls_res = runner.invoke(app, ["task", "ls"])
    assert ls_res.exit_code == 2
    assert "error:" in ls_res.output
    assert "Traceback" not in ls_res.output

    def pull_handler(_req: httpx.Request) -> httpx.Response:
        """Return an empty dict `{}` for `/tasks/{id}`."""
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(transport=httpx.MockTransport(pull_handler)),
    )
    pull_res = runner.invoke(app, ["task", "pull", TASK_UUID, str(tmp_path / "out")])
    assert pull_res.exit_code == 2
    assert "error:" in pull_res.output
    assert "Traceback" not in pull_res.output


@pytest.mark.parametrize(
    "unsafe_name",
    [
        "C:foo",
        "C:",
        "my:task",
        "trailing.",
        "what?.txt",
        "CON",
        "con.txt",
        "NUL.toml",
        ".git",
        ".hg",
        ".svn",
        "bad\x01name",
        "..",
        ".",
        "   ",
    ],
)
def test_task_pull_refuses_unsafe_or_drive_qualified_default_leaf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    login: _push.Login,
    unsafe_name: str,
) -> None:
    """Default leaves reject drive prefixes, colons, VCS dirs, and reserved names."""
    called_archive: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve an unsafe task name and record any unexpected archive fetches."""
        if request.url.path.endswith("/archive"):
            called_archive.append(request.url.path)
            return httpx.Response(200, stream=httpx.ByteStream(_archive_bytes()))
        return httpx.Response(
            200,
            json=_task_row(
                task_id=TASK_UUID,
                org="acme",
                name=unsafe_name,
                version=1,
                contributor_id="caller-1",
            ),
        )

    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = runner.invoke(app, ["task", "pull", TASK_UUID])
    assert result.exit_code == 2
    assert "explicit destination" in result.output
    assert called_archive == []
    assert list(work.iterdir()) == []


def test_task_pull_explicit_destination_allows_task_with_drive_like_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """Passing an explicit destination still pulls a task named `C:foo` cleanly."""
    archive = _archive_bytes("acme/C:foo")

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve identity, detail, and archive for `acme/C:foo`."""
        if request.url.path.endswith("/identity/current"):
            return httpx.Response(200, json={"user_id": "caller-1"})
        if request.url.path.endswith(f"/tasks/{TASK_UUID}"):
            return httpx.Response(
                200,
                json=_task_row(
                    task_id=TASK_UUID,
                    org="acme",
                    name="C:foo",
                    version=1,
                    contributor_id="caller-1",
                ),
            )
        return httpx.Response(200, stream=httpx.ByteStream(archive))

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    dest = tmp_path / "safe-dest"
    result = runner.invoke(app, ["task", "pull", TASK_UUID, str(dest)])
    assert result.exit_code == 0, result.output
    assert (dest / "task.toml").is_file()


def test_task_pull_succeeds_even_if_whoami_check_fails_after_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """Transient `/identity/current` errors do not abort a valid archive checkout."""
    archive = _archive_bytes("acme/demo")

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail identity lookup while serving valid detail and archive responses."""
        if request.url.path.endswith("/identity/current"):
            return httpx.Response(503, json={"detail": "identity unavailable"})
        if request.url.path.endswith(f"/tasks/{TASK_UUID}"):
            return httpx.Response(200, json=_task_row(task_id=TASK_UUID, version=1))
        return httpx.Response(200, stream=httpx.ByteStream(archive))

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    dest = tmp_path / "checkout"
    result = runner.invoke(app, ["task", "pull", TASK_UUID, str(dest)])
    assert result.exit_code == 0, result.output
    assert (dest / "task.toml").is_file()
    assert "fork it" not in result.output


def test_task_modules_import_no_monorepo_packages() -> None:
    """`_task_archive` and `_task_io` import zero monorepo/Harbor/GCP packages."""
    forbidden = {
        "ge_core",
        "harbor",
        "google",
        "ge_api",
        "ge_okf",
        "ge_cloud_run_identity",
    }
    pkg_dir = Path(__file__).parents[1] / "src" / "ge_cli"
    for filename in ("_task_archive.py", "_task_io.py"):
        tree = ast.parse((pkg_dir / filename).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not (imported & forbidden), (filename, imported & forbidden)
