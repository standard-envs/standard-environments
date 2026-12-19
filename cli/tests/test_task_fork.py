"""Tests for creating and checking out a private fork with the CLI."""

from __future__ import annotations

import io
import json
import os
import shlex
import stat
import tarfile
import tomllib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push, _task_io
from ge_cli.main import app

runner = CliRunner()
URL = "https://ge.test/api/ge"
KEY = "ge-sk-0123456789ab." + "s" * 32
SOURCE_ID = "eaa8e795-7d16-4670-99c9-a1c378b141aa"
LATEST_ID = "14181a5a-176f-4527-ba62-a3b5672216bd"
FORK_ID = "e9ad00b4-7224-4267-a4bb-093ddc8ba0ca"
FORK_NAME = "demo-fork-2"
FORK_QUALIFIED = "contributor/demo-fork-2"
PAID_DOWNLOAD_REFUSAL = (
    "The organization paying for this download has no prepaid credit left. "
    "Ask an owner to add credit in Settings → Charges, then retry."
)


def _task_row(
    task_id: str, org: str, name: str, version: int, *, private: bool = False
) -> dict[str, Any]:
    """Build the task version row returned by the API."""
    return {
        "task_id": task_id,
        "org": org,
        "name": name,
        "version": version,
        "contributor_id": org,
        "digest": "1" * 64 if private else "2" * 64,
        "archive_digest": "3" * 64 if private else "4" * 64,
        "state": "accepted",
        "provenance": "benchmark_reference",
        "visibility": "private" if private else "benchmark",
        "forked_from_digest": "2" * 64 if private else None,
        "title": "Demo",
        "summary": None,
        "domain": None,
        "category": None,
        "domains": [],
        "capabilities": [],
        "environments": [],
        "difficulty": None,
        "tags": [],
        "profile_version": None,
        "task_format_version": "1.4",
        "has_structured_prompt": False,
        "has_golden_trajectory": False,
        "app_slugs": [],
        "created_at": "2026-12-11T00:00:00Z",
        "superseded_by_task_id": None,
        "author_run_status": None,
        "run_readiness": {"runnable": True, "admission": "accepted", "reason": None},
        "source_benchmark": None,
        "fork_origin": None,
        "member_counts": None,
    }


def _created() -> httpx.Response:
    """Return the new server-named fork, including its exact version UUID."""
    fork = _task_row(FORK_ID, "contributor", FORK_NAME, 1, private=True)
    return httpx.Response(201, json={"forks": [fork], "benchmark": None})


def _archive() -> bytes:
    """Return the server's rewritten TOML and an executable file in a real tar."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data, mode in (
            (
                "task.toml",
                b'schema_version = "1.4"\n[task]\nname = "contributor/demo-fork-2"\n',
                0o644,
            ),
            ("solution/solve.sh", b"#!/bin/sh\ntrue\n", 0o755),
        ):
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(data), mode
            archive.addfile(entry, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Callable[[httpx.Request], httpx.Response]], list[tuple[str, str]]]:
    """Store an isolated login and attach an authorized mock HTTP transport."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.chdir(tmp_path)
    _push.save_login(_push.Login(url=URL, key=KEY))
    seen: list[tuple[str, str]] = []

    def install(
        handler: Callable[[httpx.Request], httpx.Response],
    ) -> list[tuple[str, str]]:
        """Install a request recorder before handing off to the route double."""

        def record(request: httpx.Request) -> httpx.Response:
            """Enforce configured authorization and record request order."""
            assert request.headers["authorization"] == f"Bearer {KEY}"
            seen.append((request.method, request.url.path))
            return handler(request)

        monkeypatch.setattr(
            _push,
            "client",
            lambda: httpx.Client(
                transport=httpx.MockTransport(record), follow_redirects=True
            ),
        )
        return seen

    return install


@pytest.mark.parametrize(
    ("ref", "options", "selected_id", "history_params"),
    [
        ("upstream/demo", ["--version", "2"], SOURCE_ID, {"offset": "0"}),
        ("upstream/demo", [], LATEST_ID, {"limit": "1", "offset": "0"}),
        (SOURCE_ID, [], SOURCE_ID, None),
    ],
)
def test_task_fork_downloads_exact_created_identity(
    platform, ref, options, selected_id, history_params, tmp_path: Path
) -> None:
    """Fork the selected current or historical UUID and check out the returned UUID."""
    history = "/api/ge/tasks/upstream/demo/versions"
    archive = f"/api/ge/tasks/{FORK_ID}/archive"

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve versions, create a fork, and return only the fork's bytes."""
        if request.url.path == history:
            assert dict(request.url.params) == history_params
            rows = [_task_row(LATEST_ID, "upstream", "demo", 3)]
            if history_params == {"offset": "0"}:
                rows.append(_task_row(SOURCE_ID, "upstream", "demo", 2))
            return httpx.Response(
                200, json={"items": rows, "total": 2, "limit": len(rows), "offset": 0}
            )
        if request.url.path == "/api/ge/forks":
            assert json.loads(request.content) == {"task_ids": [selected_id]}
            return _created()
        assert request.url.path == archive
        return httpx.Response(200, stream=httpx.ByteStream(_archive()))

    requests = platform(handler)
    args = ["task", "fork", ref, *options]
    if history_params is not None:
        args.insert(3, "my edits")
    dest = tmp_path / ("my edits" if history_params is not None else FORK_NAME)

    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    expected = [("POST", "/api/ge/forks"), ("GET", archive)]
    if history_params is not None:
        expected.insert(0, ("GET", history))
    assert requests == expected
    assert FORK_QUALIFIED in result.stdout and "v1" in result.stdout
    assert FORK_ID in result.stdout and "private" in result.stdout
    assert str(dest) in result.stdout
    assert "run `se push .` from the checkout directory" in result.stdout
    with (dest / "task.toml").open("rb") as stream:
        assert tomllib.load(stream)["task"]["name"] == "contributor/demo-fork-2"
    if os.name != "nt":
        assert stat.S_IMODE((dest / "solution" / "solve.sh").stat().st_mode) == 0o755


@pytest.mark.parametrize("dangling", [False, True])
def test_task_fork_explicit_collision_precedes_post(
    platform, tmp_path: Path, dangling: bool
) -> None:
    """An explicit directory or dangling symlink prevents any fork write."""
    dest = tmp_path / "occupied"
    if dangling:
        dest.symlink_to(tmp_path / "missing", target_is_directory=True)
    else:
        dest.mkdir()
    requests = platform(lambda _req: _created())

    result = runner.invoke(app, ["task", "fork", SOURCE_ID, str(dest)])

    assert result.exit_code == 2, result.output
    assert "destination already exists" in result.stderr
    assert requests == []


def test_task_fork_uuid_with_version_is_refused(platform) -> None:
    """A UUID already selects a version, so reject combining it with --version."""
    requests = platform(lambda _req: _created())

    result = runner.invoke(app, ["task", "fork", SOURCE_ID, "--version", "2"])

    assert result.exit_code == 2, result.output
    assert "cannot combine a task UUID with --version" in result.stderr
    assert requests == []


@pytest.mark.parametrize(
    "failure",
    ["download", "payment", "unpack", "existing-default", "existing-recovery"],
)
def test_task_fork_checkout_failure_reports_already_created_fork(
    platform, tmp_path: Path, failure: str
) -> None:
    """Once the write succeeds, recover the existing fork instead of forking again."""
    dest = tmp_path / "my edits"
    args = ["task", "fork", SOURCE_ID, str(dest)]
    if failure in {"existing-default", "existing-recovery"}:
        args.pop()
        dest = tmp_path / FORK_NAME
        dest.mkdir()
        (dest / "keep.txt").write_text("keep")
    if failure == "existing-recovery":
        (tmp_path / FORK_ID).mkdir()

    def handler(request: httpx.Request) -> httpx.Response:
        """Create the fork and return either unavailable or broken archive bytes."""
        if request.method == "POST":
            return _created()
        if failure == "download":
            return httpx.Response(503, json={"detail": "storage unavailable"})
        if failure == "payment":
            return httpx.Response(402, json={"detail": PAID_DOWNLOAD_REFUSAL})
        return httpx.Response(200, stream=httpx.ByteStream(b"not-a-gzip"))

    requests = platform(handler)

    result = runner.invoke(app, args)

    assert result.exit_code == 2, result.output
    assert FORK_QUALIFIED in result.stdout and "v1" in result.stdout
    assert FORK_ID in result.stdout
    if failure == "payment":
        assert "no prepaid credit left" in result.stderr
    expected = [("POST", "/api/ge/forks")]
    if failure in {"existing-default", "existing-recovery"}:
        assert "choose a new path" in result.stderr
        assert (dest / "keep.txt").read_text() == "keep"
    else:
        expected.append(("GET", f"/api/ge/tasks/{FORK_ID}/archive"))
        assert not dest.exists()
    command = f"se task pull {FORK_ID}"
    if failure == "existing-recovery":
        assert f"pass it to `{command}` as the destination" in result.stderr
        assert not any(line.startswith(command) for line in result.stderr.splitlines())
    else:
        command_line = next(
            line for line in result.stderr.splitlines() if line.startswith(command)
        )
        recovery_dest = (
            FORK_ID if failure == "existing-default" or os.name == "nt" else str(dest)
        )
        assert shlex.split(command_line) == [
            "se",
            "task",
            "pull",
            FORK_ID,
            recovery_dest,
        ]
        assert not Path(recovery_dest).exists()
    assert requests == expected


def test_task_fork_windows_recovery_uses_shell_neutral_path(
    platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows recovery uses a simple relative path a caller can copy into any shell."""
    monkeypatch.setattr(_task_io, "os", SimpleNamespace(name="nt"), raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        """Create a fork whose archive is temporarily unavailable."""
        if request.method == "POST":
            return _created()
        return httpx.Response(503, json={"detail": "storage unavailable"})

    requests = platform(handler)
    result = runner.invoke(app, ["task", "fork", SOURCE_ID, "my edit & test"])

    assert result.exit_code == 2, result.output
    assert f"se task pull {FORK_ID} {FORK_ID}" in result.stderr.splitlines()
    assert requests == [
        ("POST", "/api/ge/forks"),
        ("GET", f"/api/ge/tasks/{FORK_ID}/archive"),
    ]


@pytest.mark.parametrize("status", [None, 502, 201])
def test_task_fork_uncertain_write_is_not_repeated(
    platform, status: int | None
) -> None:
    """Check My tasks after a lost, failed, or unreadable acknowledgement."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Lose the POST response or return no reliable record of the fork."""
        if status is None:
            raise httpx.ReadTimeout("network timeout", request=request)
        return httpx.Response(status, text="unusable reply")

    requests = platform(handler)
    result = runner.invoke(app, ["task", "fork", SOURCE_ID])

    assert result.exit_code == 2, result.output
    assert "My tasks" in result.stderr and "se task ls --scope mine" in result.stderr
    assert requests == [("POST", "/api/ge/forks")]


def test_task_fork_does_not_follow_post_redirect(platform) -> None:
    """A redirect response must not replay the mutating POST."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Redirect the fork write to a second path if redirects are followed."""
        if request.url.path == "/api/ge/forks":
            return httpx.Response(307, headers={"location": "/api/ge/forks/alternate"})
        return httpx.Response(409)

    requests = platform(handler)
    result = runner.invoke(app, ["task", "fork", SOURCE_ID])

    assert result.exit_code == 2, result.output
    assert "HTTP 307" in result.stderr
    assert requests == [("POST", "/api/ge/forks")]


@pytest.mark.parametrize(
    ("status", "detail", "hint"),
    [
        (404, "source is unavailable", "version you can run"),
        (
            409,
            "legacy tarball bundle; re-store it as a layer manifest",
            "another version",
        ),
    ],
)
def test_task_fork_server_refusals_show_detail(platform, status, detail, hint) -> None:
    """Surface why the write was refused and how to pick an eligible source."""
    requests = platform(lambda _req: httpx.Response(status, json={"detail": detail}))
    result = runner.invoke(app, ["task", "fork", SOURCE_ID])

    assert result.exit_code == 2, result.output
    assert detail in result.stderr and hint in result.stderr
    assert requests == [("POST", "/api/ge/forks")]


@pytest.mark.parametrize(
    ("detail", "printed"),
    [
        ("Finish billing setup in Settings, then retry.", None),
        ("Finish billing setup in Settings", "Finish billing setup in Settings."),
        ("Is billing set up?", None),
        ("Billing check unavailable...", None),
    ],
)
def test_task_fork_payment_refusal_shows_remedy_as_sent(
    platform, detail: str, printed: str | None
) -> None:
    """A 402 on the write prints the reason with one closing mark; nothing downloads."""
    requests = platform(lambda _req: httpx.Response(402, json={"detail": detail}))

    result = runner.invoke(app, ["task", "fork", SOURCE_ID])

    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert result.stderr == f"error: task fork refused: {printed or detail}\n"
    assert requests == [("POST", "/api/ge/forks")]


@pytest.mark.parametrize(
    ("detail", "printed"),
    [
        ("Storage is down.", None),
        ("Storage is down", "Storage is down."),
        ("Is storage down?", None),
    ],
)
def test_task_fork_unconfirmed_write_closes_the_reason_once(
    platform, detail: str, printed: str | None
) -> None:
    """A 5xx reason ends in one closing mark, then comes the check-My-tasks advice."""
    platform(lambda _req: httpx.Response(503, json={"detail": detail}))

    result = runner.invoke(app, ["task", "fork", SOURCE_ID])

    assert result.exit_code == 2, result.output
    assert f"could not confirm the fork: {printed or detail} " in result.stderr
