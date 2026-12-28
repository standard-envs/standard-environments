"""Local sandbox checks, discovery and management commands."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.core import TyperGroup
from typer.main import get_command
from typer.testing import CliRunner

from ge_cli import _push, _sandbox, _sandbox_ssh
from ge_cli._sandbox import find
from ge_cli.main import app

MINIMAL = '[sandbox]\nname="build"\nsize="large"\n'
FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"
SOURCE = "9b2c1f6e-3a4d-4e5f-8a7b-1c2d3e4f5a6b"


@pytest.fixture
def sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate config home and save a fake SE login."""
    cfg = tmp_path / "se-cfg"
    cfg.mkdir()
    monkeypatch.setenv("SE_CONFIG_HOME", str(cfg))
    monkeypatch.delenv("GE_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    program = tmp_path / "bin" / "se"
    program.parent.mkdir()
    program.touch(mode=0o755)
    monkeypatch.setattr("sys.argv", [str(program)])
    _push.save_login(_push.Login(url="https://se.example/api/ge", key="key"))
    return cfg


def _sandbox_row(
    *,
    sandbox_id: str = FIRST,
    name: str = "my-team",
    user_id: str = "user-1",
    size: str = "large",
    vcpus: int = 8,
    memory_gib: int = 16,
    disk_gib: int = 100,
    hourly_price_micros: int | None = 400_000,
    state: str = "running",
    end_reason: str | None = None,
    error: str | None = None,
    launched_by: str = "user",
    launched_from: str | None = None,
    privileged: bool = True,
    repo: str | None = "my-org/my-project",
    branch: str | None = "main",
    expires_at: datetime | None = None,
    ready_at: datetime | None = None,
    ended_at: datetime | None = None,
    latest_expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Build a server-shaped SandboxRead / SandboxDetail dict."""
    now = datetime.now(UTC)
    exp = expires_at or (now + timedelta(hours=2, minutes=15))
    return {
        "sandbox_id": sandbox_id,
        "name": name,
        "user_id": user_id,
        "organization_id": None,
        "size": size,
        "vcpus": vcpus,
        "memory_gib": memory_gib,
        "disk_gib": disk_gib,
        "hourly_price_micros": hourly_price_micros,
        "state": state,
        "end_reason": end_reason,
        "error": error,
        "launched_by": launched_by,
        "launched_from": launched_from,
        "prompt": "",
        "network": "open",
        "privileged": privileged,
        "repo": repo,
        "branch": branch,
        "mcp": None,
        "created_at": now.isoformat(),
        "started_at": now.isoformat(),
        "ready_at": (ready_at or now).isoformat() if state == "running" else None,
        "expires_at": exp.isoformat(),
        "ended_at": ended_at.isoformat() if ended_at else None,
        "latest_expires_at": (
            latest_expires_at.isoformat() if latest_expires_at else None
        ),
    }


def _mock_http(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> list[tuple[str, str, dict[str, str]]]:
    """Route `_push.client` through *handler* and record `(method, path, query)`."""
    seen: list[tuple[str, str, dict[str, str]]] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        """Record the request and forward to *handler*."""
        assert request.headers["Authorization"] == "Bearer key"
        seen.append(
            (
                request.method,
                request.url.path.removeprefix("/api/ge"),
                dict(request.url.params),
            )
        )
        return handler(request)

    transport = httpx.MockTransport(dispatch)
    monkeypatch.setattr(_push, "client", lambda: httpx.Client(transport=transport))
    return seen


def test_push_skips_sandbox_for_older_task_collection(tmp_path: Path) -> None:
    """A sandbox cannot broaden an older collection to include unrelated tasks."""
    (tmp_path / "se.toml").write_text(MINIMAL)
    (tmp_path / "ge.toml").write_text('schema=1\n[tasks]\nkind="team"\nroot="cases"')
    for folder in ("cases", "other"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "task.toml").write_text("[task]")
    assert _push.task_dirs([tmp_path]) == [tmp_path.resolve() / "cases"]


@pytest.mark.parametrize(
    ("raw", "field"),
    [
        (None, "se.toml"),
        ("[broken", "se.toml"),
        ("[tasks]", "[sandbox]"),
        ('[sandbox]\nname="build"', "sandbox.size"),
        ('[sandbox]\nname="build"\nsize="tiny"', "sandbox.size"),
        (MINIMAL, "dockerfile"),
        (MINIMAL + 'privileged="false"', "privileged"),
        (MINIMAL + '[sandbox.access]\nsecrets=["KEY=hidden"]', "access.secrets"),
    ],
)
def test_check_names_the_missing_file_or_bad_field(
    tmp_path: Path, raw: str | None, field: str
) -> None:
    """Show actionable local failures without disclosing bad values."""
    if raw is not None:
        (tmp_path / "se.toml").write_text(raw)
    result = CliRunner().invoke(app, ["sandbox", "check", str(tmp_path)])
    assert result.exit_code == 2
    assert field in result.output and "hidden" not in result.output


def test_check_defaults_and_name_precedence(tmp_path: Path, monkeypatch) -> None:
    """Read the working directory under either name and describe blank starts."""
    monkeypatch.chdir(tmp_path)
    Path("ge.toml").write_text(MINIMAL)
    Path("Dockerfile").touch()
    result = CliRunner().invoke(app, ["sandbox", "check"])
    assert result.exit_code == 0
    for word in ("linux/amd64", "ARM", "idle shell", "CMD", "disk_gb", "50", "true"):
        assert word in result.output
    Path("se.toml").write_text(MINIMAL + '[sandbox.start]\ncommand="run"')
    result = CliRunner().invoke(app, ["sandbox", "check"])
    assert result.exit_code == 0
    assert "run" in result.output and "idle shell" not in result.output


def test_ls_formats_table_null_price_past_expiry_and_odd_names(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Format `ls` table with `you`, `-` price, `expired`, and safe cells."""
    now = datetime.now(UTC)
    rows = [
        _sandbox_row(
            sandbox_id=FIRST,
            name="odd\x1b[31m\nname\t1",
            user_id="user-1",
            hourly_price_micros=None,
            expires_at=now - timedelta(minutes=5),
            launched_by="user",
        ),
        _sandbox_row(
            sandbox_id=SECOND,
            name="other-box",
            user_id="colleague-9",
            hourly_price_micros=200_000,
            expires_at=now + timedelta(hours=3, minutes=10, seconds=30),
            launched_by="user",
        ),
        _sandbox_row(
            sandbox_id="33333333-3333-4333-8333-333333333333",
            name="nightly-box",
            user_id="user-1",
            state="ended",
            hourly_price_micros=400_000,
            expires_at=now - timedelta(hours=1),
            ended_at=now - timedelta(minutes=2),
            launched_by="schedule",
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve `/sandboxes` and `/identity/current`."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=rows)
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        raise AssertionError(path)

    seen = _mock_http(monkeypatch, handler)
    result = CliRunner().invoke(app, ["sandbox", "ls", "--ended"])
    assert result.exit_code == 0, result.output
    assert seen == [
        ("GET", "/sandboxes", {"ended": "true"}),
        ("GET", "/identity/current", {}),
    ]
    assert "\x1b" not in result.output
    lines = result.output.splitlines()
    assert len(lines) == 4
    assert (
        "ID" in lines[0]
        and "NAME" in lines[0]
        and "$/HOUR" in lines[0]
        and "FROM" in lines[0]
    )
    assert FIRST in lines[1]
    assert "odd?[31m?name?1" in lines[1] and "expired" in lines[1] and "you" in lines[1]
    assert " - " in lines[1]
    assert "0.20" in lines[2] and "colleague-9" in lines[2]
    assert "ended" in lines[3] and "schedule" in lines[3]

    res_live = CliRunner().invoke(app, ["sandbox", "ls"])
    assert res_live.exit_code == 0, res_live.output
    assert "ID" not in res_live.output.splitlines()[0]

    help_res = CliRunner().invoke(app, ["sandbox", "ls", "--help"])
    assert "also the ended ones" in help_res.output
    assert "recent" not in help_res.output


def test_ls_json_keeps_server_fields_and_skips_whoami(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Emit server rows unchanged on `ls --json` without calling `whoami`."""
    rows = [_sandbox_row()]
    seen = _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))
    result = CliRunner().invoke(app, ["sandbox", "ls", "--json"])
    assert result.exit_code == 0, result.output
    assert seen == [("GET", "/sandboxes", {})]
    parsed = json.loads(result.output)
    assert parsed == rows and parsed[0]["sandbox_id"] == FIRST


def test_ls_collection_404_and_402_exit_codes(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Map collection 404 to exit 2 and 402 to exit 3 with server reason."""
    _mock_http(
        monkeypatch, lambda _req: httpx.Response(404, json={"detail": "Not Found"})
    )
    res_404 = CliRunner().invoke(app, ["sandbox", "ls"])
    assert res_404.exit_code == 2
    assert "This server does not run sandboxes." in res_404.output

    _mock_http(
        monkeypatch, lambda _req: httpx.Response(402, json={"detail": "no credit"})
    )
    res_402 = CliRunner().invoke(app, ["sandbox", "ttl", "+1h", "box"])
    assert res_402.exit_code == 3
    assert "no credit" in res_402.output


def test_inspect_prints_fields_and_supports_ended_id_and_json(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`inspect` displays detail fields, omits ssh when not ready, and returns JSON."""
    now = datetime.now(UTC)
    detail = _sandbox_row(
        sandbox_id=FIRST,
        name="my-box",
        privileged=False,
        hourly_price_micros=None,
        latest_expires_at=now + timedelta(days=5),
        error="container exited",
        state="failed",
        ended_at=now,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """Return empty live list, then detail for UUID lookup."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[])
        if path == f"/sandboxes/{FIRST}":
            return httpx.Response(200, json=detail)
        raise AssertionError(path)

    _mock_http(monkeypatch, handler)
    res = CliRunner().invoke(app, ["sandbox", "inspect", FIRST])
    assert res.exit_code == 0, res.output
    assert FIRST in res.output
    assert "linux/amd64" in res.output
    assert "100 GB" in res.output
    assert "no" in res.output.lower()
    assert "container exited" in res.output
    assert "my-box.sandbox" not in res.output
    assert f"{(now + timedelta(days=5)):%Y-%m-%d}" in res.output

    res_json = CliRunner().invoke(app, ["sandbox", "inspect", FIRST, "--json"])
    assert res_json.exit_code == 0, res_json.output
    assert json.loads(res_json.output) == detail


def test_inspect_shows_ssh_line_when_connectable_running(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`inspect` prints `ssh <name>.sandbox` when running, ready, and error-free."""
    now = datetime.now(UTC)
    detail = _sandbox_row(
        sandbox_id=FIRST,
        name="live-box",
        state="running",
        ready_at=now,
        latest_expires_at=now + timedelta(days=2),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve live list and detail."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[detail])
        if path == f"/sandboxes/{FIRST}":
            return httpx.Response(200, json=detail)
        raise AssertionError(path)

    _mock_http(monkeypatch, handler)
    res = CliRunner().invoke(app, ["sandbox", "inspect", "live-box"])
    assert res.exit_code == 0, res.output
    assert "ssh live-box.sandbox" in res.output

    not_ready = _sandbox_row(
        sandbox_id=FIRST, name="live-box", state="running", ready_at=now
    )
    not_ready["ready_at"] = None
    _mock_http(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json=[not_ready] if req.url.path.endswith("/sandboxes") else not_ready,
        ),
    )
    res_nr = CliRunner().invoke(app, ["sandbox", "inspect", "live-box"])
    assert res_nr.exit_code == 0 and "live-box.sandbox" not in res_nr.output

    errored = _sandbox_row(
        sandbox_id=FIRST,
        name="live-box",
        state="running",
        ready_at=now,
        error="setup failed",
    )
    _mock_http(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json=[errored] if req.url.path.endswith("/sandboxes") else errored,
        ),
    )
    res_err = CliRunner().invoke(app, ["sandbox", "inspect", "live-box"])
    assert res_err.exit_code == 0 and "live-box.sandbox" not in res_err.output


def test_ttl_read_extend_validation_and_lost_connection(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test `ttl` read, `+DURATION` validation, and no-retry on transport loss."""
    now = datetime.now(UTC)
    row = _sandbox_row(
        sandbox_id=FIRST, name="box", expires_at=now + timedelta(hours=1)
    )
    extended = _sandbox_row(
        sandbox_id=FIRST, name="box", expires_at=now + timedelta(hours=5)
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """Handle list, detail, and TTL POST."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[row])
        if path == f"/sandboxes/{FIRST}" and request.method == "GET":
            return httpx.Response(200, json=row)
        if path == f"/sandboxes/{FIRST}/ttl" and request.method == "POST":
            assert json.loads(request.content) == {"add": "4h"}
            return httpx.Response(200, json=extended)
        raise AssertionError((request.method, path))

    seen = _mock_http(monkeypatch, handler)
    res_read = CliRunner().invoke(app, ["sandbox", "ttl", "box"])
    assert res_read.exit_code == 0, res_read.output
    assert all(method == "GET" for method, _, _ in seen)
    res_read_json = CliRunner().invoke(app, ["sandbox", "ttl", "box", "--json"])
    assert res_read_json.exit_code == 0 and json.loads(res_read_json.stdout) == row

    seen.clear()
    res_ext = CliRunner().invoke(app, ["sandbox", "ttl", "+4h", "box"])
    assert res_ext.exit_code == 0, res_ext.output
    assert ("POST", f"/sandboxes/{FIRST}/ttl", {}) in seen
    res_ext_json = CliRunner().invoke(app, ["sandbox", "ttl", "+4h", "box", "--json"])
    assert res_ext_json.exit_code == 0
    assert json.loads(res_ext_json.stdout) == extended

    for bad_args in (
        ["sandbox", "ttl", "4h", "box"],
        ["sandbox", "ttl", "+0h", "box"],
        ["sandbox", "ttl", "+-1h", "box"],
        ["sandbox", "ttl", "+4h"],
        ["sandbox", "ttl", "+1d", "box"],
    ):
        bad = CliRunner().invoke(app, bad_args)
        assert bad.exit_code == 2, (bad_args, bad.output)

    post_calls = 0

    def drop_post(request: httpx.Request) -> httpx.Response:
        """Fail the POST with a transport error without retrying."""
        nonlocal post_calls
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[row])
        if path == f"/sandboxes/{FIRST}/ttl":
            post_calls += 1
            raise httpx.ReadTimeout("timed out", request=request)
        raise AssertionError(path)

    _mock_http(monkeypatch, drop_post)
    res_lost = CliRunner().invoke(app, ["sandbox", "ttl", "+4h", "box"])
    assert res_lost.exit_code == 2
    assert post_calls == 1
    assert "ttl box" in res_lost.output and "may have been added" in res_lost.output


def test_rm_requires_force_without_tty_and_says_files_are_saved_first(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Require `--force` off-TTY, say files are saved first, and send empty POST."""
    called = False

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        """Fail if HTTP runs before checking terminal/`--force`."""
        nonlocal called
        called = True
        return httpx.Response(500)

    from ge_cli import _sandbox

    _mock_http(monkeypatch, fail_if_called)
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: False)
    res_notty = CliRunner().invoke(app, ["sandbox", "rm", "box"])
    assert res_notty.exit_code == 2
    assert "--force" in res_notty.output
    assert "its files are saved first" in res_notty.output.lower()
    assert not called

    row = _sandbox_row(sandbox_id=FIRST, name="box", state="running")
    posts: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve live list and delete POST."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[row])
        if path == f"/sandboxes/{FIRST}/delete" and request.method == "POST":
            posts.append(request.content)
            return httpx.Response(202, json=row)
        raise AssertionError(path)

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: True)
    res_no = CliRunner().invoke(app, ["sandbox", "rm", "box"], input="n\n")
    assert res_no.exit_code == 1
    assert "Its files are saved first" in res_no.output
    assert posts == []

    res_enter = CliRunner().invoke(app, ["sandbox", "rm", "box"], input="\n")
    assert res_enter.exit_code == 1
    assert posts == []

    res_yes = CliRunner().invoke(app, ["sandbox", "rm", "box"], input="y\n")
    assert res_yes.exit_code == 0, res_yes.output
    assert posts == [b""]
    assert "delete requested; box: running" in res_yes.output
    assert "deleted" not in res_yes.output.lower()

    res_tty_json_no = CliRunner().invoke(
        app, ["sandbox", "rm", "box", "--json"], input="n\n"
    )
    assert res_tty_json_no.exit_code == 1
    assert res_tty_json_no.stdout == ""
    assert "Its files are saved first" in res_tty_json_no.stderr

    res_tty_json_yes = CliRunner().invoke(
        app, ["sandbox", "rm", "box", "--json"], input="y\n"
    )
    assert res_tty_json_yes.exit_code == 0
    assert res_tty_json_yes.stdout.startswith("{")
    assert json.loads(res_tty_json_yes.stdout) == row
    assert "Its files are saved first" in res_tty_json_yes.stderr

    monkeypatch.setattr(_sandbox, "_is_tty", lambda: False)
    res_force = CliRunner().invoke(app, ["sandbox", "rm", "-f", "box", "--json"])
    assert res_force.exit_code == 0, res_force.output
    assert json.loads(res_force.output) == row


def test_rm_help_and_force_option_say_files_are_saved_first() -> None:
    """Pin the help wording of `rm` and its `--force` option.

    Review note: the help text is the wording under test; the old text fails it.
    """
    root = get_command(app)
    assert isinstance(root, TyperGroup)
    sandbox = root.commands["sandbox"]
    assert isinstance(sandbox, TyperGroup)
    command = sandbox.commands["rm"]
    force = next(p for p in command.params if p.name == "force")
    assert "Its files are saved first unless --discard." in (command.help or "")
    assert "Its files are saved first unless --discard." in str(
        getattr(force, "help", "")
    )


def _serve_box(posts: list[bytes]) -> Any:
    """Serve one running `box` and record the body of each delete POST."""
    row = _sandbox_row(sandbox_id=FIRST, name="box", state="running")

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the live list and the delete POST."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[row])
        if path == f"/sandboxes/{FIRST}/delete" and request.method == "POST":
            posts.append(request.content)
            return httpx.Response(202, json=row)
        raise AssertionError(path)

    return handler


def test_rm_discard_with_force_posts_discard_true_without_asking(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--discard --force` asks nothing and posts `{"discard": true}`, tty or not."""
    from ge_cli import _sandbox

    posts: list[bytes] = []
    _mock_http(monkeypatch, _serve_box(posts))
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: False)
    res_notty = CliRunner().invoke(
        app, ["sandbox", "rm", "box", "--discard", "--force"]
    )
    assert res_notty.exit_code == 0, res_notty.output
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: True)
    res_tty = CliRunner().invoke(app, ["sandbox", "rm", "box", "--discard", "--force"])
    assert res_tty.exit_code == 0, res_tty.output
    assert "without saving?" not in res_tty.output
    assert [json.loads(body) for body in posts] == [{"discard": True}] * 2


def test_rm_discard_asks_once_and_posts_only_on_yes(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--discard` names what is lost, and sends nothing unless the answer is yes."""
    from ge_cli import _sandbox

    posts: list[bytes] = []
    _mock_http(monkeypatch, _serve_box(posts))
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: True)
    args = ["sandbox", "rm", "box", "--discard"]

    res_no = CliRunner().invoke(app, args, input="n\n")
    assert res_no.exit_code == 1
    assert res_no.output.count("[y/N]") == 1
    assert (
        "Delete box without saving? Its files, its unpushed commits and its save "
        "paths are lost. [y/N]" in res_no.output
    )
    assert posts == []

    res_enter = CliRunner().invoke(app, args, input="\n")
    assert res_enter.exit_code == 1
    assert posts == []

    res_yes = CliRunner().invoke(app, args, input="y\n")
    assert res_yes.exit_code == 0, res_yes.output
    assert [json.loads(body) for body in posts] == [{"discard": True}]


def test_rm_discard_without_force_or_terminal_refuses_and_names_force(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--discard` with no terminal and no `--force` deletes nothing and exits 2."""
    from ge_cli import _sandbox

    posts: list[bytes] = []
    _mock_http(monkeypatch, _serve_box(posts))
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: False)
    res = CliRunner().invoke(app, ["sandbox", "rm", "box", "--discard"])
    assert res.exit_code == 2
    assert "--force" in res.output
    assert "without saving" in res.output
    assert posts == []


def test_rm_force_and_short_f_send_no_discard(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plain `--force` and `-f` post an empty body, so the service saves first."""
    from ge_cli import _sandbox

    posts: list[bytes] = []
    _mock_http(monkeypatch, _serve_box(posts))
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: False)
    for flag in ("--force", "-f"):
        res = CliRunner().invoke(app, ["sandbox", "rm", "box", flag])
        assert res.exit_code == 0, res.output
    assert posts == [b"", b""]


def test_rm_duplicate_names_lists_ids(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two live sandboxes with the same name print both ids and delete neither."""
    rows = [
        _sandbox_row(sandbox_id=FIRST, name="dup"),
        _sandbox_row(sandbox_id=SECOND, name="dup"),
    ]
    seen = _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))
    res = CliRunner().invoke(app, ["sandbox", "rm", "--force", "dup"])
    assert res.exit_code == 2
    assert FIRST in res.output and SECOND in res.output
    assert seen == [("GET", "/sandboxes", {})]


def test_cp_copies_one_way_or_the_other(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`cp` runs `scp -s -r` with the remote side as `<id>.sandbox:<path>`."""
    rows = [_sandbox_row(sandbox_id=FIRST, name="box")]
    _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))
    ran: list[list[str]] = []

    def fake_run(argv: list[str]) -> Any:
        """Record the scp argv and exit 0."""
        ran.append(argv)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(_sandbox_ssh.subprocess, "run", fake_run)
    up = CliRunner().invoke(app, ["sandbox", "cp", "./file", "box:/tmp/file"])
    assert up.exit_code == 0, up.output
    down = CliRunner().invoke(app, ["sandbox", "cp", "box:/tmp/dir", "./dir"])
    assert down.exit_code == 0, down.output
    assert len(ran) == 2
    assert ran[0][0:3] == ["scp", "-s", "-r"]
    assert "-q" not in ran[0]
    assert ran[0][-2:] == ["./file", f"{FIRST}.sandbox:/tmp/file"]
    assert ran[1][-2:] == [f"{FIRST}.sandbox:/tmp/dir", "./dir"]
    assert all("-F" in argv for argv in ran)


def test_cp_makes_a_dash_name_local_and_refuses_a_bare_dash(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local name starting with `-` gains `./`, and `-` alone is refused."""
    rows = [_sandbox_row(sandbox_id=FIRST, name="box")]
    _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))
    ran: list[list[str]] = []

    def fake_run(argv: list[str]) -> Any:
        """Record the scp argv."""
        ran.append(argv)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(_sandbox_ssh.subprocess, "run", fake_run)
    res = CliRunner().invoke(
        app, ["sandbox", "cp", "--", "-oProxyCommand=x", "box:/tmp/x"]
    )
    assert res.exit_code == 0, res.output
    assert ran[0][-2:] == ["./-oProxyCommand=x", f"{FIRST}.sandbox:/tmp/x"]

    bare = CliRunner().invoke(app, ["sandbox", "cp", "-", "box:/tmp/x"])
    assert bare.exit_code == 2
    assert "stdin" in bare.output
    assert len(ran) == 1


def test_cp_escapes_a_pattern_in_a_remote_source(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`*`, `?` and `[` in a remote source are escaped so the name means itself."""
    rows = [_sandbox_row(sandbox_id=FIRST, name="box")]
    _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))
    ran: list[list[str]] = []

    def fake_run(argv: list[str]) -> Any:
        """Record the scp argv."""
        ran.append(argv)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(_sandbox_ssh.subprocess, "run", fake_run)
    res = CliRunner().invoke(app, ["sandbox", "cp", "box:/tmp/a[1].txt", "./out"])
    assert res.exit_code == 0, res.output
    assert ran[0][-2] == f"{FIRST}.sandbox:/tmp/a\\[1].txt"
    slash = CliRunner().invoke(app, ["sandbox", "cp", "box:/tmp/a\\b[1]*.txt", "./out"])
    assert slash.exit_code == 0, slash.output
    assert ran[1][-2] == f"{FIRST}.sandbox:/tmp/a\\\\b\\[1]\\*.txt"


def test_cp_refuses_a_missing_side_and_two_remote_sides(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No sandbox side, or two, exits 2 and runs no `scp`."""
    rows = [_sandbox_row(sandbox_id=FIRST, name="box")]
    _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))
    ran: list[list[str]] = []
    monkeypatch.setattr(
        _sandbox_ssh.subprocess,
        "run",
        lambda argv: ran.append(argv) or type("Result", (), {"returncode": 0})(),
    )
    none = CliRunner().invoke(app, ["sandbox", "cp", "./a", "./b"])
    assert none.exit_code == 2
    assert "one side names a sandbox" in none.output
    both = CliRunner().invoke(app, ["sandbox", "cp", "box:/a", "box:/b"])
    assert both.exit_code == 2
    assert "two sandboxes" in both.output
    assert ran == []


def test_cp_says_when_scp_is_missing(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A machine with no `scp` exits 2 and names it, before any copy."""
    rows = [_sandbox_row(sandbox_id=FIRST, name="box")]
    _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))

    def missing(argv: list[str]) -> Any:
        """The failure `subprocess.run` raises when `scp` is not installed."""
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    monkeypatch.setattr(_sandbox_ssh.subprocess, "run", missing)
    res = CliRunner().invoke(app, ["sandbox", "cp", "./file", "box:/tmp/file"])
    assert res.exit_code == 2
    assert "scp was not found on PATH" in res.output


def test_cp_help_says_how_a_path_is_read(
    sandbox_env: Path,
) -> None:
    """Help names the work folder, followed links and a local name with a colon."""
    res = CliRunner().invoke(app, ["sandbox", "cp", "--help"])
    assert res.exit_code == 0
    text = " ".join(res.output.split())
    assert "work folder" in text
    assert "Links are followed" in text
    assert "./a:b" in text


def test_cp_treats_a_leading_colon_as_a_local_name(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A side starting with `:` is local, as `scp` reads it."""
    rows = [_sandbox_row(sandbox_id=FIRST, name="box")]
    _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))
    ran: list[list[str]] = []

    def fake_run(argv: list[str]) -> Any:
        """Record the scp argv and exit 0."""
        ran.append(argv)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(_sandbox_ssh.subprocess, "run", fake_run)
    res = CliRunner().invoke(app, ["sandbox", "cp", ":foo", "box:/tmp/x"])
    assert res.exit_code == 0, res.output
    assert ran[0][-2:] == [":foo", f"{FIRST}.sandbox:/tmp/x"]


def test_cp_reads_dot_names_before_a_colon_as_sandbox_names(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`.` and `..` before a colon are sandbox names, not local paths."""
    rows = [_sandbox_row(sandbox_id=FIRST, name="box")]
    _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))
    ran: list[list[str]] = []
    monkeypatch.setattr(
        _sandbox_ssh.subprocess,
        "run",
        lambda argv: ran.append(argv) or type("Result", (), {"returncode": 0})(),
    )
    for name in (".", ".."):
        res = CliRunner().invoke(app, ["sandbox", "cp", f"{name}:foo", "box:/tmp/x"])
        assert res.exit_code == 2, res.output
        assert "two sandboxes" in res.output
    assert ran == []


def test_exec_preserves_spaces_uses_no_pty_and_returns_exit_code(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Join `exec` args with `shlex.join`, pass `-T`, and return command exit code."""
    rows = [_sandbox_row(sandbox_id=FIRST, name="box")]
    _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))
    ran: list[list[str]] = []

    def fake_run(argv: list[str]) -> Any:
        """Record ssh argv and exit 7."""
        ran.append(argv)
        return type("Result", (), {"returncode": 7})()

    monkeypatch.setattr(_sandbox_ssh.subprocess, "run", fake_run)
    res = CliRunner().invoke(
        app, ["sandbox", "exec", "box", "--", "python", "-c", "print('hi there')"]
    )
    assert res.exit_code == 7
    assert len(ran) == 1
    assert "-T" in ran[0]
    assert ran[0][-2:] == ["--", "python -c 'print('\"'\"'hi there'\"'\"')'"]

    missing_cmd = CliRunner().invoke(app, ["sandbox", "exec", "box"])
    assert missing_cmd.exit_code == 2


def test_ls_empty_and_rm_503_and_collection_404_routes(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Handle empty `ls`, `rm` 503 retry message, and collection 404 routes."""
    from ge_cli import _sandbox

    _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=[]))
    res_empty = CliRunner().invoke(app, ["sandbox", "ls"])
    assert res_empty.exit_code == 0
    assert "No sandboxes." in res_empty.output

    _mock_http(
        monkeypatch, lambda _req: httpx.Response(404, json={"detail": "Not Found"})
    )
    for route in ("/sandbox-setups", "/sandbox-sizes"):
        with pytest.raises(_push.PushRefused, match="This server does not run"):
            _sandbox.request("GET", route)

    row = _sandbox_row(sandbox_id=FIRST, name="box")

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve list and 503 delete failure."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[row])
        if path == f"/sandboxes/{FIRST}/delete":
            return httpx.Response(
                503, json={"detail": "The delete was not confirmed. Try again."}
            )
        raise AssertionError(path)

    _mock_http(monkeypatch, handler)
    res_503 = CliRunner().invoke(app, ["sandbox", "rm", "-f", "box"])
    assert res_503.exit_code == 2
    assert "The delete was not confirmed. Try again." in res_503.output


def test_ttl_warns_may_have_been_added_on_5xx_and_unreadable_not_4xx(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Warn on 5xx or non-JSON TTL POST answers, and keep 4xx clean."""
    row = _sandbox_row(sandbox_id=FIRST, name="box")

    for bad_resp in (
        httpx.Response(500, json={"detail": "boom"}),
        httpx.Response(504, text="gateway timeout"),
        httpx.Response(200, text="<html>maintenance</html>"),
    ):
        post_calls = 0

        def ambig_handler(
            request: httpx.Request, resp: httpx.Response = bad_resp
        ) -> httpx.Response:
            """Return live row on GET and ambiguous response on TTL POST."""
            nonlocal post_calls
            path = request.url.path.removeprefix("/api/ge")
            if path == "/sandboxes":
                return httpx.Response(200, json=[row])
            if path == f"/sandboxes/{FIRST}/ttl":
                post_calls += 1
                return resp
            raise AssertionError(path)

        _mock_http(monkeypatch, ambig_handler)
        res = CliRunner().invoke(app, ["sandbox", "ttl", "+4h", "box"])
        assert res.exit_code == 2
        assert post_calls == 1
        assert "may have been added" in res.stderr and "ttl box" in res.stderr

    for status, expected_code in (
        (401, 2),
        (402, 3),
        (403, 2),
        (404, 2),
        (409, 2),
        (422, 2),
    ):

        def err_handler(request: httpx.Request, code: int = status) -> httpx.Response:
            """Return live row on GET and definite 4xx refusal on TTL POST."""
            path = request.url.path.removeprefix("/api/ge")
            if path == "/sandboxes":
                return httpx.Response(200, json=[row])
            if path == f"/sandboxes/{FIRST}/ttl":
                return httpx.Response(code, json={"detail": f"refused {code}"})
            raise AssertionError(path)

        _mock_http(monkeypatch, err_handler)
        res = CliRunner().invoke(app, ["sandbox", "ttl", "+4h", "box"])
        assert res.exit_code == expected_code
        assert "may have been added" not in res.stderr


def test_rm_id_shaped_arg_matches_ids_only(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`rm` with a UUID that is another sandbox's name deletes nothing."""
    rows = [_sandbox_row(sandbox_id=FIRST, name=SECOND)]

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve `/sandboxes` only; fail if `/delete` is ever called."""
        assert request.url.path.removeprefix("/api/ge") == "/sandboxes"
        return httpx.Response(200, json=rows)

    seen = _mock_http(monkeypatch, handler)
    res = CliRunner().invoke(app, ["sandbox", "rm", "-f", SECOND])
    assert res.exit_code == 2
    assert f"no sandbox named {SECOND}" in res.stderr
    assert seen == [("GET", "/sandboxes", {})]


def test_ls_formats_fractional_prices_up_to_four_decimals(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep at least 2 decimals and up to 4 when micro-dollars need them."""
    rows = [
        _sandbox_row(
            sandbox_id=FIRST,
            name="a",
            hourly_price_micros=125_000,
            launched_by="schedule",
        ),
        _sandbox_row(
            sandbox_id=SECOND,
            name="b",
            hourly_price_micros=4_000,
            launched_by="schedule",
        ),
        _sandbox_row(
            sandbox_id="33333333-3333-4333-8333-333333333333",
            name="c",
            hourly_price_micros=0,
            launched_by="schedule",
        ),
    ]
    _mock_http(monkeypatch, lambda _req: httpx.Response(200, json=rows))
    res = CliRunner().invoke(app, ["sandbox", "ls"])
    assert res.exit_code == 0, res.output
    assert "0.125 " in res.output
    assert "0.004 " in res.output
    assert "0.00 " in res.output


def test_canonical_id_only_rule_for_inspect_ttl_exec_and_ssh_connect(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Canonical IDs match IDs only; `inspect` goes straight to detail without list."""
    ended_id = SECOND
    live_imposter = _sandbox_row(sandbox_id=FIRST, name=ended_id)
    ended_detail = _sandbox_row(
        sandbox_id=ended_id,
        name="actual-ended",
        state="ended",
        ended_at=datetime.now(UTC),
    )

    def inspect_handler(request: httpx.Request) -> httpx.Response:
        """Forbid `/sandboxes` list when `inspect` receives a canonical UUID."""
        path = request.url.path.removeprefix("/api/ge")
        if path == f"/sandboxes/{ended_id}":
            return httpx.Response(200, json=ended_detail)
        raise AssertionError(path)

    seen = _mock_http(monkeypatch, inspect_handler)
    res_ins = CliRunner().invoke(app, ["sandbox", "inspect", ended_id])
    assert res_ins.exit_code == 0, res_ins.output
    assert "actual-ended" in res_ins.output
    assert seen == [("GET", f"/sandboxes/{ended_id}", {})]

    def live_only_handler(request: httpx.Request) -> httpx.Response:
        """Allow only `GET /sandboxes` and fail on any detail/ttl/connection call."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[live_imposter])
        raise AssertionError((request.method, path))

    seen_ttl = _mock_http(monkeypatch, live_only_handler)
    res_ttl = CliRunner().invoke(app, ["sandbox", "ttl", ended_id])
    assert res_ttl.exit_code == 2
    assert f"no sandbox named {ended_id}" in res_ttl.stderr
    assert seen_ttl == [("GET", "/sandboxes", {})]

    ran: list[list[str]] = []
    monkeypatch.setattr(_sandbox_ssh.subprocess, "run", lambda argv: ran.append(argv))
    seen_exec = _mock_http(monkeypatch, live_only_handler)
    res_exec = CliRunner().invoke(app, ["sandbox", "exec", ended_id, "--", "true"])
    assert res_exec.exit_code == 2
    assert f"no sandbox named {ended_id}" in res_exec.stderr
    assert seen_exec == [("GET", "/sandboxes", {})]
    assert ran == []

    seen_conn = _mock_http(monkeypatch, live_only_handler)
    res_conn = CliRunner().invoke(
        app,
        [
            "sandbox",
            "ssh-connect",
            "--dir",
            str(sandbox_env / "ssh"),
            "--socket-dir",
            str(sandbox_env / "sock"),
            f"{ended_id}.sandbox",
        ],
    )
    assert res_conn.exit_code == 2
    assert f"no sandbox named {ended_id}" in res_conn.stderr
    assert seen_conn == [("GET", "/sandboxes", {})]


def test_noncanonical_uuid_spellings_and_32_hex_name_behave_as_names(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """32-hex names work everywhere (including `rm`); brace/URN forms are names."""
    hex32 = "a" * 32
    hex_row = _sandbox_row(sandbox_id=FIRST, name=hex32)
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve live list, detail, and record delete for FIRST."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[hex_row])
        if path == f"/sandboxes/{FIRST}" and request.method == "GET":
            return httpx.Response(200, json=hex_row)
        if path == f"/sandboxes/{FIRST}/delete" and request.method == "POST":
            deleted.append(FIRST)
            return httpx.Response(202, json=hex_row)
        raise AssertionError((request.method, path))

    _mock_http(monkeypatch, handler)
    res_ls = CliRunner().invoke(app, ["sandbox", "inspect", hex32])
    assert res_ls.exit_code == 0 and FIRST in res_ls.output

    res_rm_hex = CliRunner().invoke(app, ["sandbox", "rm", "-f", hex32])
    assert res_rm_hex.exit_code == 0, res_rm_hex.output
    assert deleted == [FIRST]

    for bad_spelling in (f"{{{FIRST}}}", f"urn:uuid:{FIRST}"):
        seen = _mock_http(monkeypatch, handler)
        res_bad = CliRunner().invoke(app, ["sandbox", "rm", "-f", bad_spelling])
        assert res_bad.exit_code == 2
        assert f"no sandbox named {bad_spelling.lower()}" in res_bad.stderr
        assert seen == [("GET", "/sandboxes", {})]
        assert deleted == [FIRST]


def test_inspect_duplicate_names_ssh_line_uses_typed_id(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When two sandboxes share a name, `inspect <id>` suggests `ssh <id>.sandbox`."""
    now = datetime.now(UTC)
    one = _sandbox_row(sandbox_id=FIRST, name="box", state="running", ready_at=now)
    two = _sandbox_row(sandbox_id=SECOND, name="box", state="running", ready_at=now)

    def handler(request: httpx.Request) -> httpx.Response:
        """Return detail for FIRST when queried by ID."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[one, two])
        if path == f"/sandboxes/{FIRST}":
            return httpx.Response(200, json=one)
        raise AssertionError(path)

    _mock_http(monkeypatch, handler)
    res = CliRunner().invoke(app, ["sandbox", "inspect", FIRST])
    assert res.exit_code == 0, res.output
    assert f"ssh {FIRST}.sandbox" in res.output
    assert "ssh box.sandbox" not in res.output


ME = "user-1"
ORG = "99999999-9999-4999-8999-999999999999"
SECRET = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
SECRET_VALUE = "sk-made-up-1190"


def _entry(
    *,
    name: str,
    owner_key: str = f"user:{ME}",
    secret_id: str | None = SECRET,
    kind: str = "stand_in",
    hosts: list[str] | None = None,
    header: str | None = "Authorization",
    value_format: str | None = "Bearer {value}",
    source: str = "sandbox",
) -> dict[str, Any]:
    """One sandbox-secret preview entry, in the server's shape."""
    return {
        "source": source,
        "owner_key": owner_key,
        "name": name,
        "kind": kind,
        "hosts": ["api.example.com"] if hosts is None else hosts,
        "header": header,
        "value_format": value_format,
        "secret_id": secret_id,
        "label": None,
        "available": True,
        "selected": False,
    }


def _preview(*entries: dict[str, Any]) -> dict[str, Any]:
    """A `GET /sandbox-secrets` body with the registry names the CLI needs."""
    return {
        "presets": {
            "LINEAR_API_KEY": {
                "variables": ["LINEAR_API_KEY"],
                "hosts": ["api.linear.app"],
                "header": "Authorization",
                "value_format": "{value}",
            },
            "OPENAI_API_KEY": {
                "variables": ["OPENAI_API_KEY"],
                "hosts": ["api.openai.com"],
                "header": "Authorization",
                "value_format": "Bearer {value}",
            },
            "GITHUB": {
                "variables": ["GH_TOKEN", "GITHUB_TOKEN"],
                "hosts": ["github.com", "api.github.com"],
                "header": "Authorization",
                "value_format": "Bearer {value}",
            },
        },
        "entries": list(entries),
    }


def _refused(code: tuple[int, Any]) -> httpx.Response:
    """One recorded refusal: bytes stay raw, anything else is a JSON body."""
    status, payload = code
    if isinstance(payload, bytes):
        return httpx.Response(status, content=payload)
    body = payload if isinstance(payload, dict) else {"detail": payload}
    return httpx.Response(status, json=body)


class _Secrets:
    """Record secret calls and answer them from a small in-memory store."""

    def __init__(self, preview: dict[str, Any]) -> None:
        self.preview = preview
        self.created: list[dict[str, Any]] = []
        self.replaced: list[tuple[str, str]] = []
        self.deleted: list[str] = []
        self.status: dict[str, tuple[int, Any]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Serve identity and the sandbox-secret routes; a key cannot list orgs."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": ME})
        if path == "/organizations":
            return httpx.Response(403, json={"detail": "Not authenticated"})
        if path == "/sandbox-secrets" and request.method == "GET":
            return httpx.Response(200, json=self.preview)
        if path == "/sandbox-secrets" and request.method == "POST":
            code = self.status.get("POST")
            if code:
                return _refused(code)
            body = json.loads(request.content)
            self.created.append(body)
            return httpx.Response(201, json=_entry(name=body["name"]))
        if path.endswith("/value") and request.method == "PUT":
            code = self.status.get("PUT")
            if code:
                return _refused(code)
            body = json.loads(request.content)
            self.replaced.append((path.split("/")[2], body["value"]))
            return httpx.Response(200, json=_entry(name="x"))
        if path.startswith("/sandbox-secrets/") and request.method == "DELETE":
            code = self.status.get("DELETE")
            if code:
                return _refused(code)
            self.deleted.append(path.split("/")[2])
            return httpx.Response(204)
        raise AssertionError(f"{request.method} {path}")


def _secret(
    monkeypatch: pytest.MonkeyPatch, preview: dict[str, Any]
) -> tuple[_Secrets, list[Any]]:
    """Stand up the mock server and return its store and the calls seen."""
    store = _Secrets(preview)
    return store, _mock_http(monkeypatch, store.handler)


def test_registry_secret_created_from_stdin(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registry login is saved as a build credential without printing its value."""
    store, _ = _secret(monkeypatch, _preview())
    result = CliRunner().invoke(
        app,
        [
            "sandbox",
            "secret",
            "set-registry",
            "PULL",
            "--registry",
            "ghcr.io",
            "--username",
            "alice",
            "--password-stdin",
        ],
        input=SECRET_VALUE + "\n",
    )
    assert result.exit_code == 0, result.output
    assert store.created == [
        {
            "name": "PULL",
            "kind": "registry",
            "hosts": ["ghcr.io"],
            "organization_id": None,
            "username": "alice",
            "value": SECRET_VALUE,
        }
    ]
    assert SECRET_VALUE not in result.output


def test_registry_secret_rotation_and_listing(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Docker Hub alias rotates the same destination and lists its build role."""
    entry = _entry(
        name="PULL",
        kind="registry",
        hosts=["index.docker.io"],
        header=None,
        value_format=None,
    )
    store, _ = _secret(monkeypatch, _preview(entry))
    result = CliRunner().invoke(
        app,
        [
            "sandbox",
            "secret",
            "set-registry",
            "PULL",
            "--registry",
            "docker.io",
            "--username",
            "alice",
        ],
        input=SECRET_VALUE,
    )
    assert result.exit_code == 0, result.output
    assert store.replaced == [(SECRET, SECRET_VALUE)]
    listing = CliRunner().invoke(app, ["sandbox", "secret", "ls"])
    assert listing.exit_code == 0, listing.output
    assert "builder pulls only" in listing.stdout


def test_registry_secret_refuses_changed_destination(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing credential cannot be redirected to another registry."""
    entry = _entry(
        name="PULL", kind="registry", hosts=["ghcr.io"], header=None, value_format=None
    )
    store, _ = _secret(monkeypatch, _preview(entry))
    result = CliRunner().invoke(
        app,
        [
            "sandbox",
            "secret",
            "set-registry",
            "PULL",
            "--registry",
            "other.example",
            "--username",
            "alice",
        ],
        input=SECRET_VALUE,
    )
    assert result.exit_code == 2
    assert "differs: hosts" in result.stderr
    assert not store.created and not store.replaced


@pytest.mark.parametrize("saved", [False, True])
def test_registry_secret_names_a_refused_username(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch, saved: bool
) -> None:
    """A refused username is named, on a new credential and on a rotation."""
    entry = _entry(
        name="PULL", kind="registry", hosts=["ghcr.io"], header=None, value_format=None
    )
    store, _ = _secret(monkeypatch, _preview(*([entry] if saved else [])))
    store.status["PUT" if saved else "POST"] = (422, "invalid username")
    command = ["sandbox", "secret", "set-registry", "PULL", "--registry", "ghcr.io"]
    result = CliRunner().invoke(
        app, [*command, "--username", "al:ice"], input=SECRET_VALUE
    )
    assert result.exit_code == 2
    assert result.stderr.strip().endswith("invalid username")
    assert SECRET_VALUE not in result.output


def test_secret_set_reads_stdin_and_posts_a_stand_in(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new registry name is created from stdin, and the value stays hidden."""
    store, seen = _secret(monkeypatch, _preview())
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set", "LINEAR_API_KEY"],
        input=SECRET_VALUE + "\n",
    )
    assert res.exit_code == 0, res.output
    assert store.created == [
        {
            "name": "LINEAR_API_KEY",
            "kind": "stand_in",
            "organization_id": None,
            "value": SECRET_VALUE,
        }
    ]
    assert ("PUT",) not in {(m,) for m, _, _ in seen}
    assert "saved LINEAR_API_KEY" in res.stdout
    assert SECRET_VALUE not in res.stdout and SECRET_VALUE not in res.stderr


def test_secret_value_never_reaches_output(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server refusal that repeats the value prints the status instead."""
    store, _ = _secret(monkeypatch, _preview())
    store.status["POST"] = (422, f"rejected {SECRET_VALUE}")
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set", "LINEAR_API_KEY"],
        input=SECRET_VALUE + "\n",
    )
    assert res.exit_code == 2
    assert res.stderr.strip().endswith("HTTP 422")
    assert SECRET_VALUE not in res.stdout and SECRET_VALUE not in res.stderr


def test_secret_set_updates_when_hosts_differ_only_in_form(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Other case, other order and a repeated host all count as the same set."""
    entry = _entry(
        name="MINE",
        hosts=["b.example.com", "a.example.com", "a.example.com"],
        header="X-Token",
        value_format="{value}",
    )
    store, _ = _secret(monkeypatch, _preview(entry))
    res = CliRunner().invoke(
        app,
        [
            "sandbox",
            "secret",
            "set-custom",
            "--env",
            "MINE",
            "--host",
            "A.Example.com",
            "--host",
            "b.example.com.",
            "--header",
            "x-token",
            "--format",
            "{value}",
        ],
        input=SECRET_VALUE,
    )
    assert res.exit_code == 0, res.output
    assert store.replaced == [(SECRET, SECRET_VALUE)]
    assert "updated MINE" in res.stdout


def test_secret_set_custom_refuses_a_different_host(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host the stored set does not have exits 2 and writes nothing."""
    entry = _entry(name="MINE", hosts=["api.example.com"])
    store, seen = _secret(monkeypatch, _preview(entry))
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set-custom", "--env", "MINE", "--host", "other.example"],
        input=SECRET_VALUE,
    )
    assert res.exit_code == 2
    assert "MINE differs: hosts" in res.stderr
    assert not store.created and not store.replaced
    assert all(method == "GET" for method, _, _ in seen)


def test_secret_set_saves_beside_a_provider_key(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider entry of a preset name is left alone and a sandbox secret saved."""
    provider = _entry(
        name="OPENAI_API_KEY", source="provider", secret_id=None, owner_key=f"user:{ME}"
    )
    store, _ = _secret(monkeypatch, _preview(provider))
    res = CliRunner().invoke(
        app, ["sandbox", "secret", "set", "OPENAI_API_KEY"], input=SECRET_VALUE + "\n"
    )
    assert res.exit_code == 0, res.output
    assert store.created[0]["name"] == "OPENAI_API_KEY"
    assert not store.replaced
    assert "saved OPENAI_API_KEY" in res.stdout


def test_secret_set_names_the_registry_for_an_unknown_name(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name outside the presets exits 2 and lists the names `set` knows."""
    _, seen = _secret(monkeypatch, _preview())
    read: list[bytes] = []

    def _record(name: str) -> str:
        """Note that a value was asked for, and give an empty one."""
        read.append(name.encode())
        return ""

    monkeypatch.setattr("ge_cli._sandbox._read_value", _record)
    res = CliRunner().invoke(app, ["sandbox", "secret", "set", "NOPE"])
    assert res.exit_code == 2
    assert read == []
    res = CliRunner().invoke(
        app, ["sandbox", "secret", "set", "GH_TOKEN"], input=SECRET_VALUE + "\n"
    )
    assert res.exit_code == 0, res.output
    assert "saved GITHUB" in res.stdout
    res = CliRunner().invoke(
        app, ["sandbox", "secret", "set", "NOPE"], input=SECRET_VALUE + "\n"
    )
    assert res.exit_code == 2
    assert "secret set-custom" in res.stderr
    assert "GITHUB" in res.stderr and "LINEAR_API_KEY" in res.stderr
    assert all(method == "GET" for method, _, _ in seen[-1:])


def test_secret_plain_and_other_owner_are_not_changed(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain entry is refused, and an organization's entry is not the personal one."""
    plain = _entry(name="LINEAR_API_KEY", kind="plain")
    store, _ = _secret(monkeypatch, _preview(plain))
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set", "LINEAR_API_KEY"],
        input=SECRET_VALUE + "\n",
    )
    assert res.exit_code == 2
    assert "differs: kind" in res.stderr
    assert not store.replaced and not store.created

    fallback = _entry(name="LINEAR_API_KEY", owner_key=f"org_member:{ORG}")
    store, _ = _secret(monkeypatch, _preview(fallback))
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set", "LINEAR_API_KEY"],
        input=SECRET_VALUE + "\n",
    )
    assert res.exit_code == 0, res.output
    assert store.created and not store.replaced


def test_secret_value_bytes(sandbox_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-text exits 2; empty and an interior newline reach the server."""
    store, _ = _secret(monkeypatch, _preview())
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set", "LINEAR_API_KEY"],
        input=b"\xff\xfe",
    )
    assert res.exit_code == 2
    assert "not text" in res.stderr
    assert not store.created

    for raw in (b"", b"one\ntwo"):
        store, _ = _secret(monkeypatch, _preview())
        res = CliRunner().invoke(
            app, ["sandbox", "secret", "set", "LINEAR_API_KEY"], input=raw
        )
        assert store.created[-1]["value"] == raw.decode()


def test_secret_second_create_and_lost_answer(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 409 names the clash; a 503 says the save may have landed."""
    store, _ = _secret(monkeypatch, _preview())
    store.status["POST"] = (409, "sandbox secret name already in use")
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set", "LINEAR_API_KEY"],
        input=SECRET_VALUE + "\n",
    )
    assert res.exit_code == 2
    assert "LINEAR_API_KEY is already in use" in res.stderr

    for status in (500, 503):
        store.status["POST"] = (status, f"failed on {SECRET_VALUE}")
        res = CliRunner().invoke(
            app,
            ["sandbox", "secret", "set", "LINEAR_API_KEY"],
            input=SECRET_VALUE + "\n",
        )
        assert res.exit_code == 2
        assert f"HTTP {status}" in res.stderr
        assert "may have landed" in res.stderr and "again" in res.stderr
        assert SECRET_VALUE not in res.stdout and SECRET_VALUE not in res.stderr


def test_secret_put_removed_meanwhile(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 404 on the value replacement says the secret was removed."""
    entry = _entry(
        name="LINEAR_API_KEY", hosts=["api.linear.app"], value_format="{value}"
    )
    store, _ = _secret(monkeypatch, _preview(entry))
    store.status["PUT"] = (404, "no such sandbox secret")
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set", "LINEAR_API_KEY"],
        input=SECRET_VALUE + "\n",
    )
    assert res.exit_code == 2
    assert "removed" in res.stderr


def test_secret_org_and_json(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--org` sends the id, names it in `--json`, and never looks up a name."""
    own = _entry(
        name="LINEAR_API_KEY", hosts=["api.linear.app"], value_format="{value}"
    )
    shared = _entry(
        name="LINEAR_API_KEY",
        owner_key=f"org_member:{ORG}",
        secret_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        hosts=["api.linear.app"],
        value_format="{value}",
    )
    store, seen = _secret(monkeypatch, _preview(own, shared))
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set", "--org", ORG, "--json", "LINEAR_API_KEY"],
        input=SECRET_VALUE + "\n",
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == {
        "name": "LINEAR_API_KEY",
        "action": "updated",
        "organization_id": ORG,
    }
    assert store.replaced[0][0] == "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    listed = [query for _, path, query in seen if path == "/sandbox-secrets"]
    assert listed == [{"organization_id": ORG}]
    assert not [path for _, path, _ in seen if path == "/organizations"]


def test_secret_hidden_prompt_and_closed_input(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A terminal reads a hidden prompt, and a closed input sends an empty value."""
    asked: list[str] = []

    def prompt(name: str) -> str:
        """Record the name asked for and return the value."""
        asked.append(name)
        return SECRET_VALUE

    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    monkeypatch.setattr("ge_cli._sandbox._prompt_value", prompt)
    store, _ = _secret(monkeypatch, _preview())
    res = CliRunner().invoke(app, ["sandbox", "secret", "set", "LINEAR_API_KEY"])
    assert res.exit_code == 0, res.output
    assert asked == ["LINEAR_API_KEY"]
    assert store.created[0]["value"] == SECRET_VALUE
    assert SECRET_VALUE not in res.stdout

    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)
    store, _ = _secret(monkeypatch, _preview())
    res = CliRunner().invoke(
        app, ["sandbox", "secret", "set", "LINEAR_API_KEY"], input=b""
    )
    assert store.created[-1]["value"] == ""


def test_secret_402_exits_3(sandbox_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 402 on the secret write exits 3, and its text never holds the value."""
    store, _ = _secret(monkeypatch, _preview())
    store.status["POST"] = (402, f"no credit for {SECRET_VALUE}")
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set", "LINEAR_API_KEY"],
        input=SECRET_VALUE + "\n",
    )
    assert res.exit_code == 3
    assert "No prepaid credit left; add credit in Settings." in res.stderr
    assert SECRET_VALUE not in res.stdout and SECRET_VALUE not in res.stderr


def _disguises(value: str) -> list[str]:
    """Spellings a server could use to hand a value back."""
    import base64
    from urllib.parse import quote

    return [value, quote(value), base64.b64encode(value.encode()).decode(), value[::-1]]


def test_secret_write_refusal_hides_every_spelling(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the value is sent, no status prints anything the server wrote."""
    value = "p@ss/word"
    spells = _disguises(value)
    entry = _entry(
        name="LINEAR_API_KEY", hosts=["api.linear.app"], value_format="{value}"
    )
    shapes = (
        lambda text: text,
        lambda text: {"detail": [{"msg": text}]},
        lambda text: text.encode("utf-16"),
    )
    cases = (
        (method, status, shape)
        for method in ("POST", "PUT")
        for status in (402, 404, 409, 422, 500)
        for shape in shapes
    )
    for method, status, shape in cases:
        preview = _preview(entry) if method == "PUT" else _preview()
        store, _ = _secret(monkeypatch, preview)
        store.status[method] = (status, shape(" ".join(spells)))
        res = CliRunner().invoke(
            app,
            ["sandbox", "secret", "set", "LINEAR_API_KEY"],
            input=value + "\n",
        )
        assert res.exit_code == (3 if status == 402 else 2)
        shown = res.stdout + res.stderr
        assert not any(spell in shown for spell in spells), shown


def test_secret_lost_answer_once(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 5xx, a broken body and a lost connection each say it once."""
    entry = _entry(
        name="LINEAR_API_KEY", hosts=["api.linear.app"], value_format="{value}"
    )
    for method in ("POST", "PUT"):
        for status in (500, 503, 200):
            store, _ = _secret(
                monkeypatch, _preview(entry) if method == "PUT" else _preview()
            )
            store.status[method] = (
                status,
                b"\xff not json" if status == 200 else "failed",
            )
            res = CliRunner().invoke(
                app,
                ["sandbox", "secret", "set", "LINEAR_API_KEY"],
                input=SECRET_VALUE + "\n",
            )
            assert res.exit_code == 2
            assert res.stderr.count("may have landed") == 1, res.stderr
            if status == 200:
                assert "could not be read" in res.stderr

    def fail(request: httpx.Request) -> httpx.Response:
        """Drop the connection once the write is sent."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": ME})
        if request.method == "GET":
            present = _preview(entry) if seen else _preview()
            seen.append(request.method)
            return httpx.Response(200, json=present)
        raise httpx.ConnectError("reset")

    seen: list[str] = []
    for _ in ("POST", "PUT"):
        _mock_http(monkeypatch, fail)
        res = CliRunner().invoke(
            app,
            ["sandbox", "secret", "set", "LINEAR_API_KEY"],
            input=SECRET_VALUE + "\n",
        )
        assert res.exit_code == 2
        assert "The connection was lost" in res.stderr
        assert res.stderr.count("may have landed") == 1


def test_secret_422_names_only_a_known_field(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 422 keeps `invalid <field>` for a field the server knows, else the status."""
    store, _ = _secret(monkeypatch, _preview())
    store.status["POST"] = (422, "invalid hosts")
    res = CliRunner().invoke(
        app, ["sandbox", "secret", "set", "LINEAR_API_KEY"], input=SECRET_VALUE + "\n"
    )
    assert "invalid hosts" in res.stderr
    store.status["POST"] = (422, "invalid password")
    res = CliRunner().invoke(
        app, ["sandbox", "secret", "set", "LINEAR_API_KEY"], input=SECRET_VALUE + "\n"
    )
    assert res.stderr.strip().endswith("HTTP 422")


def test_secret_escaped_value_hidden(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A structured detail that repeats an escaped value prints the status."""
    value = "a\\b"
    store, _ = _secret(monkeypatch, _preview())
    store.status["POST"] = (422, {"detail": [{"msg": f"rejected {value!r}"}]})
    res = CliRunner().invoke(
        app, ["sandbox", "secret", "set", "LINEAR_API_KEY"], input=value + "\n"
    )
    assert res.exit_code == 2
    assert res.stderr.strip().endswith("HTTP 422")
    assert ascii(value)[1:-1] not in res.stderr


def test_secret_server_without_sandboxes(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 404 on the secret list says the server runs no sandboxes."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the secret routes as a server without them."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandbox-secrets":
            return httpx.Response(404, json={"detail": "Not Found"})
        raise AssertionError(path)

    _mock_http(monkeypatch, handler)
    res = CliRunner().invoke(app, ["sandbox", "secret", "set", "LINEAR_API_KEY"])
    assert res.exit_code == 2
    assert "This server does not run sandboxes." in res.stderr
    res = CliRunner().invoke(
        app, ["sandbox", "secret", "set", "--org", ORG, "LINEAR_API_KEY"]
    )
    assert res.exit_code == 2
    assert "Not Found" in res.stderr
    assert "does not run sandboxes" not in res.stderr


def test_secret_org_not_an_id(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name where an id belongs stops before the value or the server."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail if the command reaches the server at all."""
        raise AssertionError(request.url.path)

    _mock_http(monkeypatch, handler)
    res = CliRunner().invoke(
        app,
        ["sandbox", "secret", "set", "--org", "shared", "LINEAR_API_KEY"],
        input=SECRET_VALUE + "\n",
    )
    assert res.exit_code == 2
    assert "--org takes the organization's id" in res.stderr
    assert SECRET_VALUE not in res.stdout and SECRET_VALUE not in res.stderr


THEIRS = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def _both(name: str) -> dict[str, Any]:
    """A preview holding *name* as your own secret and as the organization's."""
    return _preview(
        _entry(name=name, owner_key=f"org_member:{ORG}", secret_id=THEIRS),
        _entry(name=name),
    )


@pytest.mark.parametrize(("flags", "deleted"), [([], SECRET), (["--org", ORG], THEIRS)])
def test_secret_rm_deletes_only_the_named_owner(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    deleted: str,
) -> None:
    """`--org` picks the organization's secret, and its absence picks yours."""
    store, _ = _secret(monkeypatch, _both("X"))
    res = CliRunner().invoke(app, ["sandbox", "secret", "rm", "X", "--force", *flags])
    assert res.exit_code == 0, res.output
    assert store.deleted == [deleted]
    assert res.stdout == "deleted X\n"


@pytest.mark.parametrize(
    ("custom", "deleted", "said"),
    [(False, SECRET, "GITHUB"), (True, THEIRS, "GH_TOKEN")],
)
def test_secret_rm_names_what_it_deletes(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    custom: bool,
    deleted: str,
    said: str,
) -> None:
    """A variable finds its preset, unless a secret has that very name."""
    extra = [_entry(name="GH_TOKEN", secret_id=THEIRS)] if custom else []
    store, _ = _secret(monkeypatch, _preview(_entry(name="GITHUB"), *extra))
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    res = CliRunner().invoke(
        app, ["sandbox", "secret", "rm", "GH_TOKEN", "--json"], input="y\n"
    )
    assert res.exit_code == 0, res.output
    assert f"Delete your secret {said}? Sandboxes" in res.stderr
    assert store.deleted == [deleted]
    assert json.loads(res.stdout) == {
        "name": said,
        "action": "deleted",
        "organization_id": None,
    }


@pytest.mark.parametrize(
    ("flags", "whose"), [([], "your"), (["--org", ORG], "the organization's")]
)
def test_secret_rm_asks_first_and_no_keeps_it(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    whose: str,
) -> None:
    """The question says running sandboxes lose it; anything but yes deletes nothing."""
    store, _ = _secret(monkeypatch, _both("X"))
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    res = CliRunner().invoke(app, ["sandbox", "secret", "rm", "X", *flags], input="\n")
    assert res.exit_code == 1, res.output
    assert res.stderr == (
        f"Delete {whose} secret X? Sandboxes that use it, running ones too, "
        "lose it. [y/N]: "
    )
    assert store.deleted == [] and res.stdout == ""


def test_secret_rm_without_a_terminal_needs_force(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nobody to ask it stops before any call."""
    store, seen = _secret(monkeypatch, _preview(_entry(name="X")))
    res = CliRunner().invoke(app, ["sandbox", "secret", "rm", "X"])
    assert res.exit_code == 2
    assert "pass --force to delete" in res.stderr
    assert seen == []


@pytest.mark.parametrize(
    ("name", "flags", "said"),
    [
        ("OPENAI_API_KEY", [], "OPENAI_API_KEY is managed in Settings > Credentials"),
        (
            "OPENAI_API_KEY",
            ["--org", ORG],
            "the organization has no sandbox secret named OPENAI_API_KEY",
        ),
        ("NOPE", [], "you have no sandbox secret named NOPE"),
    ],
)
def test_secret_rm_deletes_nothing_it_does_not_own(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    flags: list[str],
    said: str,
) -> None:
    """A provider key and an unknown name are refused, and nothing is deleted."""
    provider = _entry(name="OPENAI_API_KEY", source="provider", secret_id=None)
    store, _ = _secret(monkeypatch, _preview(provider))
    res = CliRunner().invoke(app, ["sandbox", "secret", "rm", name, "--force", *flags])
    assert res.exit_code == 2
    assert said in res.stderr
    assert store.deleted == []


@pytest.mark.parametrize(
    ("status", "body", "said"),
    [
        (404, "no such sandbox secret or workspace", "X was already gone"),
        (503, "write failed", "HTTP 503; X may be deleted"),
        (200, b"<html>", "answer could not be read; X may be deleted"),
        (409, "held by the server", "held by the server"),
    ],
)
def test_secret_rm_refusals(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: Any,
    said: str,
) -> None:
    """A delete that did not answer 204 never says `deleted`."""
    store, _ = _secret(monkeypatch, _preview(_entry(name="X")))
    store.status["DELETE"] = (status, body)
    res = CliRunner().invoke(app, ["sandbox", "secret", "rm", "X", "--force"])
    assert res.exit_code == 2
    assert said in res.stderr
    assert "deleted X" not in res.output


def test_secret_rm_lost_answer_names_the_list_to_check(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dropped connection may have deleted it; `--org` is in the command to check."""
    preview = _both("X")

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the list and drop the delete."""
        if request.method == "DELETE":
            raise httpx.ReadError("dropped")
        return httpx.Response(200, json=preview)

    _mock_http(monkeypatch, handler)
    res = CliRunner().invoke(
        app, ["sandbox", "secret", "rm", "X", "--force", "--org", ORG]
    )
    assert res.exit_code == 2
    assert "The connection was lost; X may be deleted" in res.stderr
    assert f"`se sandbox secret ls --org {ORG}`" in res.stderr


def test_secret_ls_table(sandbox_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One line per entry: owner, what the agent gets, hosts and where it lives."""
    provider = _entry(name="OPENAI_API_KEY", source="provider", secret_id=None)
    proxy = _entry(
        name="OPENAI_PROXY",
        source="proxy",
        secret_id=None,
        kind="plain",
        hosts=[],
    )
    proxy.update(label="work key", available=False)
    theirs = _entry(
        name="GITHUB", owner_key=f"org_member:{ORG}", hosts=["a.io", "b.io"]
    )
    preview = _preview(proxy, provider, theirs)
    _, seen = _secret(monkeypatch, preview)
    res = CliRunner().invoke(app, ["sandbox", "secret", "ls", "--org", ORG])
    assert res.exit_code == 0, res.output
    import re

    rows = [re.split(r" {2,}", line) for line in res.stdout.splitlines()]
    assert rows == [
        ["NAME", "OWNER", "AGENT GETS", "HOSTS", "NOTE"],
        ["GITHUB", "organization", "a made-up value", "a.io,b.io"],
        [
            "OPENAI_API_KEY",
            "you",
            "a made-up value",
            "api.example.com",
            "from Settings > Credentials",
        ],
        [
            "OPENAI_PROXY",
            "you",
            "the value itself",
            "-",
            "from Settings > Credentials (work key); not available to a sandbox",
        ],
    ]
    assert seen == [("GET", "/sandbox-secrets", {"organization_id": ORG})]

    res = CliRunner().invoke(app, ["sandbox", "secret", "ls", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == preview["entries"]


def test_secret_ls_empty_and_a_bodyless_read(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No secrets is one line; only a DELETE may answer without a body."""
    store, _ = _secret(monkeypatch, _preview())
    res = CliRunner().invoke(app, ["sandbox", "secret", "ls"])
    assert res.exit_code == 0, res.output
    assert res.stdout == "No secrets.\n"

    _mock_http(monkeypatch, lambda request: httpx.Response(204))
    res = CliRunner().invoke(app, ["sandbox", "secret", "ls"])
    assert res.exit_code == 2
    assert "invalid JSON from server" in res.stderr


def _write_setup_folder(folder: Path, toml: str = MINIMAL) -> None:
    """Create a minimal sandbox folder with se.toml and Dockerfile."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "se.toml").write_text(toml, encoding="utf-8")
    (folder / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")


def _sse_body(*events: tuple[str, object]) -> bytes:
    """Encode `(event, data)` pairs into UTF-8 SSE wire bytes."""
    chunks: list[str] = []
    for event, data in events:
        payload = json.dumps(data) if not isinstance(data, str) else data
        if event == "message":
            chunks.append(f"data: {payload}\n\n")
        else:
            chunks.append(f"event: {event}\ndata: {payload}\n\n")
    return "".join(chunks).encode("utf-8")


class _BuildServer:
    """Fake sandbox server enforcing API-key, body-field, revision, and SSE rules."""

    def __init__(self, *, user_id: str = "user-1") -> None:
        """Initialize empty setups/builds state with configurable queues."""
        self.user_id = user_id
        self.setup_id = FIRST
        self.revision_id = SECOND
        self.image_id = "33333333-3333-4333-8333-333333333333"
        self.latest_revision_id = SECOND
        self.stream_steps: list[httpx.Response | BaseException] = []
        self.image_states: list[dict[str, Any]] = []
        self.workspace_status: int | None = None
        self.workspace: dict[str, Any] = {"organization_id": None, "name": None}
        self.sandboxes_status: int = 200
        self.whoami_status: int | None = None
        self.setup_status: int | None = None
        self.image_start_error: tuple[int, str] | None = None
        self.image_start_raise: BaseException | None = None
        self.get_setup_status: int | None = None
        self.get_setup_steps: list[httpx.Response] = []
        self.setup_calls: list[dict[str, Any]] = []
        self.image_calls: list[dict[str, Any]] = []
        self.get_setup_calls: list[dict[str, str]] = []
        self.stream_calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Dispatch request with the real server's refusals."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/organizations":
            return httpx.Response(
                403,
                json={
                    "detail": (
                        "this change takes a signed-in browser session, not an API key"
                    )
                },
            )
        if path == "/identity/current" and request.method == "GET":
            if self.whoami_status is not None:
                return httpx.Response(self.whoami_status, json={"detail": "down"})
            return httpx.Response(200, json={"user_id": self.user_id})
        if path == "/sandbox-workspace" and request.method == "GET":
            if self.workspace_status is not None:
                return httpx.Response(
                    self.workspace_status, json={"detail": "Not Found"}
                )
            return httpx.Response(200, json=self.workspace)
        if path == "/sandboxes" and request.method == "GET":
            if self.sandboxes_status != 200:
                return httpx.Response(
                    self.sandboxes_status, json={"detail": "Not Found"}
                )
            return httpx.Response(200, json=[])
        if path == "/sandbox-setups" and request.method == "POST":
            if self.setup_status is not None:
                return httpx.Response(self.setup_status, json={"detail": "Not Found"})
            self.setup_calls.append(
                {
                    "content_type": request.headers.get("content-type"),
                    "bytes": len(request.content),
                    "params": dict(request.url.params),
                }
            )
            return httpx.Response(
                201,
                json={
                    "setup_id": self.setup_id,
                    "revision_id": self.revision_id,
                    "number": 4,
                    "build_hash": "h1",
                    "source_digest": "d1",
                    "commit_sha": None,
                },
            )
        if (
            path == f"/sandbox-setups/{self.setup_id}/images"
            and request.method == "POST"
        ):
            raw = request.content.decode("utf-8") if request.content else "{}"
            body = json.loads(raw)
            if not isinstance(body, dict) or set(body) - {"revision_id", "pull"}:
                return httpx.Response(
                    422, json={"detail": "expected optional revision_id and pull"}
                )
            self.image_calls.append(body)
            if self.image_start_raise is not None:
                raise self.image_start_raise
            if self.image_start_error is not None:
                code, detail = self.image_start_error
                return httpx.Response(code, json={"detail": detail})
            if body.get("revision_id") not in (None, self.latest_revision_id):
                return httpx.Response(
                    409,
                    json={
                        "detail": (
                            "This setup has a newer revision. Load it and try again."
                        )
                    },
                )
            return httpx.Response(200, json={"id": self.image_id})
        if path == f"/sandbox-setups/{self.setup_id}" and request.method == "GET":
            self.get_setup_calls.append(dict(request.url.params))
            if self.get_setup_steps:
                return self.get_setup_steps.pop(0)
            if self.get_setup_status is not None:
                return httpx.Response(
                    self.get_setup_status, json={"detail": "no such setup"}
                )
            state = (
                self.image_states.pop(0)
                if self.image_states
                else {"id": self.image_id, "state": "ready", "error": None, "lines": []}
            )
            return httpx.Response(
                200,
                json={
                    "setup_id": self.setup_id,
                    "name": "build",
                    "user_id": self.user_id,
                    "organization_id": None,
                    "manifest_path": "se.toml",
                    "repo": None,
                    "branch": None,
                    "created_at": datetime.now(UTC).isoformat(),
                    "revision": {
                        "setup_id": self.setup_id,
                        "revision_id": self.revision_id,
                        "number": 4,
                        "build_hash": "h1",
                        "source_digest": "d1",
                        "commit_sha": None,
                        "manifest": {},
                        "created_by": self.user_id,
                        "created_at": datetime.now(UTC).isoformat(),
                    },
                    "latest_image": state,
                    "ready_for_current_revision": False,
                },
            )
        if path == "/live/stream" and request.method == "GET":
            subject = dict(request.url.params).get("s", "")
            self.stream_calls.append(subject)
            step = self.stream_steps.pop(0)
            if isinstance(step, BaseException):
                raise step
            return step
        raise AssertionError((request.method, path))


def test_build_uploads_starts_image_streams_logs_and_succeeds(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`se sandbox build` uploads, builds, streams logs via SSE, and exits 0."""
    folder = tmp_path / "app"
    _write_setup_folder(folder)
    server = _BuildServer()
    server.stream_steps = [
        httpx.Response(
            200,
            content=_sse_body(
                ("ready", [f"sandboxes:{server.user_id}"]),
                ("heartbeat", {}),
                ("message", ["sandboxes:other-user"]),
                ("message", [f"sandboxes:{server.user_id}"]),
                ("resync", {}),
            ),
        )
    ]
    server.image_states = [
        {
            "id": server.image_id,
            "state": "building",
            "error": None,
            "lines": [
                {
                    "entry_id": "e1",
                    "logged_at": datetime.now(UTC).isoformat(),
                    "line": "step 1",
                }
            ],
        },
        {
            "id": server.image_id,
            "state": "building",
            "error": None,
            "lines": [
                {
                    "entry_id": "e2",
                    "logged_at": datetime.now(UTC).isoformat(),
                    "line": "step 2",
                }
            ],
        },
        {
            "id": server.image_id,
            "state": "ready",
            "error": None,
            "lines": [],
        },
    ]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 0, res.output
    assert server.setup_calls[0]["content_type"] == "application/gzip"
    assert server.image_calls == [{"revision_id": server.revision_id}]
    assert server.stream_calls == [f"sandboxes:{server.user_id}"]
    # Only ready, matching message, and resync read the setup.
    assert server.get_setup_calls == [
        {"image_id": server.image_id},
        {"image_id": server.image_id, "log_after": "e1"},
        {"image_id": server.image_id, "log_after": "e2"},
    ]
    assert "step 1" in res.output and "step 2" in res.output
    assert server.image_id in res.output


def test_build_pull_flag_sends_pull_true(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`se sandbox build --pull` asks the server to build again on pull."""
    folder = tmp_path / "app"
    _write_setup_folder(folder)
    server = _BuildServer()
    server.stream_steps = [
        httpx.Response(
            200, content=_sse_body(("ready", [f"sandboxes:{server.user_id}"]))
        )
    ]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", "--pull", str(folder)])
    assert res.exit_code == 0, res.output
    assert server.image_calls == [{"revision_id": server.revision_id, "pull": True}]


def test_build_failed_image_and_json_output(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed build emits JSON to stdout, error to stderr, and exits 1."""
    folder = tmp_path / "app"
    _write_setup_folder(folder)
    server = _BuildServer()
    server.stream_steps = [
        httpx.Response(
            200, content=_sse_body(("ready", [f"sandboxes:{server.user_id}"]))
        )
    ]
    server.image_states = [
        {
            "id": server.image_id,
            "state": "failed",
            "error": "Dockerfile exit 1",
            "lines": [],
        }
    ]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", "--json", str(folder)])
    assert res.exit_code == 1
    assert json.loads(res.stdout) == {
        "setup_id": server.setup_id,
        "revision_id": server.revision_id,
        "image_id": server.image_id,
        "state": "failed",
        "error": "Dockerfile exit 1",
    }
    assert "Dockerfile exit 1" in res.stderr


def test_build_revision_conflict_collection_404_credit_402_and_access_removed(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refuses 409 revision conflict, 404 collection, 402 balance, and lost access."""
    folder = tmp_path / "app"
    _write_setup_folder(folder)

    # 409 on stale revision does not retry.
    server = _BuildServer()
    server.latest_revision_id = "99999999-9999-4999-8999-999999999999"
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert len(server.image_calls) == 1
    assert "newer revision" in res.stderr

    # 404 on /sandbox-setups says server does not run sandboxes.
    server = _BuildServer()
    server.setup_status = 404
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert "does not run sandboxes" in res.stderr

    # 402 on POST /images exits 3.
    server = _BuildServer()
    server.image_start_error = (402, "no credit left")
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 3
    assert "no credit left" in res.stderr

    # 404 while polling image (access removed) exits 2.
    server = _BuildServer()
    server.stream_steps = [
        httpx.Response(
            200, content=_sse_body(("ready", [f"sandboxes:{server.user_id}"]))
        )
    ]
    server.get_setup_status = 404
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert "no such setup" in res.stderr


def test_build_reconnects_on_drop_refuses_empty_ready_handles_ctrl_c_and_has_no_org(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests failure backoff, empty ready refusal, Ctrl-C billing note, and no --org."""
    folder = tmp_path / "app"
    _write_setup_folder(folder)
    sleeps: list[float] = []
    monkeypatch.setattr("ge_cli._sandbox.time.sleep", sleeps.append)

    server = _BuildServer()
    server.stream_steps = [
        httpx.Response(503, json={"detail": "unavailable"}),
        httpx.Response(
            200,
            content=_sse_body(
                ("ready", [f"sandboxes:{server.user_id}"]),
                ("message", [f"sandboxes:{server.user_id}"]),
            ),
        ),
    ]
    server.image_states = [
        {"id": server.image_id, "state": "building", "error": None, "lines": []},
        {"id": server.image_id, "state": "ready", "error": None, "lines": []},
    ]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 0, res.output
    # First 503 slept 2s backoff; connected stream read on ready + message.
    assert sleeps == [2.0]

    # Empty ready (server lacks sandboxes in LIVE_KINDS) fails fast without retrying.
    sleeps.clear()
    server = _BuildServer()
    server.stream_steps = [httpx.Response(200, content=_sse_body(("ready", [])))]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert sleeps == []
    assert "live sandbox updates" in res.stderr.lower()

    # Ctrl-C prints that build keeps running and is paid for.
    server = _BuildServer()
    server.stream_steps = [KeyboardInterrupt()]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 130
    assert "keeps running" in res.stderr and "billed" in res.stderr

    # build has no --org option (ADR-0014).
    res = CliRunner().invoke(app, ["sandbox", "build", "--org", FIRST, str(folder)])
    assert res.exit_code == 2


def test_build_refuses_missing_dockerfile_and_standin_enforces_server_rules(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing Dockerfile stops pre-upload; stand-in refuses keys & extra fields."""
    folder = tmp_path / "app"
    folder.mkdir()
    (folder / "se.toml").write_text(MINIMAL, encoding="utf-8")
    server = _BuildServer()
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert server.setup_calls == []

    # Stand-in reproduces real server's SessionUser 403 and BuildRequest 422.
    with _push.client() as http:
        org_res = http.get(
            "https://se.example/api/ge/organizations",
            headers={"Authorization": "Bearer key"},
        )
        assert org_res.status_code == 403
        img_res = http.post(
            f"https://se.example/api/ge/sandbox-setups/{FIRST}/images",
            headers={"Authorization": "Bearer key"},
            json={"organization_id": SECOND},
        )
        assert img_res.status_code == 422


def test_build_retries_read_503_drains_paged_logs_and_handles_edge_failures(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests 503 retry in _wait_live, log draining on fail, early Ctrl-C, bad JSON."""
    folder = tmp_path / "app"
    _write_setup_folder(folder)
    sleeps: list[float] = []
    monkeypatch.setattr("ge_cli._sandbox.time.sleep", sleeps.append)

    # 1. Transient 503 on GET setup inside _wait_live retries with backoff and succeeds.
    server = _BuildServer()
    server.stream_steps = [
        httpx.Response(
            200, content=_sse_body(("ready", [f"sandboxes:{server.user_id}"]))
        ),
        httpx.Response(
            200, content=_sse_body(("ready", [f"sandboxes:{server.user_id}"]))
        ),
    ]
    server.get_setup_steps = [httpx.Response(503, json={"detail": "busy"})]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 0, res.output
    assert sleeps == [2.0]
    assert len(server.get_setup_calls) == 2

    # 2. Terminal failed state drains remaining log pages until empty.
    server = _BuildServer()
    server.stream_steps = [
        httpx.Response(
            200, content=_sse_body(("ready", [f"sandboxes:{server.user_id}"]))
        )
    ]
    ts = datetime.now(UTC).isoformat()
    server.image_states = [
        {
            "id": server.image_id,
            "state": "failed",
            "error": "boom",
            "lines": [{"entry_id": "e1", "logged_at": ts, "line": "page-1"}],
        },
        {
            "id": server.image_id,
            "state": "failed",
            "error": "boom",
            "lines": [{"entry_id": "e2", "logged_at": ts, "line": "page-2"}],
        },
        {"id": server.image_id, "state": "failed", "error": "boom", "lines": []},
    ]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 1
    assert "page-1" in res.output and "page-2" in res.output
    assert server.get_setup_calls == [
        {"image_id": server.image_id},
        {"image_id": server.image_id, "log_after": "e1"},
        {"image_id": server.image_id, "log_after": "e2"},
    ]

    # 3. Ctrl-C while starting image prints billing note and exits 130 cleanly.
    server = _BuildServer()
    server.image_start_raise = KeyboardInterrupt()
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 130
    assert "billed" in res.stderr and not isinstance(res.exception, KeyboardInterrupt)

    # 4. Missing required field in latest_image returns error exit 2, not KeyError.
    server = _BuildServer()
    server.stream_steps = [
        httpx.Response(
            200, content=_sse_body(("ready", [f"sandboxes:{server.user_id}"]))
        )
    ]
    server.image_states = [{"id": server.image_id, "lines": []}]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert "'state'" in res.stderr


def test_build_files_workspace_checks_whoami_before_post_and_notes_blank_command(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests workspace filing, 404 probes, free whoami, and idle shell note."""
    folder = tmp_path / "app"
    _write_setup_folder(folder)

    # 1. Shared organization files POST /sandbox-setups?organization_id=<uuid>;
    # blank command prints idle shell note.
    server = _BuildServer()
    server.workspace = {"organization_id": SECOND, "name": "Acme"}
    server.stream_steps = [
        httpx.Response(
            200, content=_sse_body(("ready", [f"sandboxes:{server.user_id}"]))
        )
    ]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 0, res.output
    assert server.setup_calls[0]["params"] == {"organization_id": SECOND}
    assert "blank start.command opens an idle shell" in res.output

    # 2. Personal workspace sends no organization_id; non-blank omits note.
    folder_cmd = tmp_path / "app-cmd"
    _write_setup_folder(folder_cmd, MINIMAL + '[sandbox.start]\ncommand = "echo hi"\n')
    server = _BuildServer()
    server.workspace = {"organization_id": None, "name": None}
    server.stream_steps = [
        httpx.Response(
            200, content=_sse_body(("ready", [f"sandboxes:{server.user_id}"]))
        )
    ]
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder_cmd)])
    assert res.exit_code == 0, res.output
    assert server.setup_calls[0]["params"] == {}
    assert "idle shell" not in res.output

    # 3. 404 on /sandbox-workspace + 404 on /sandboxes -> no sandboxes, no upload.
    server = _BuildServer()
    server.workspace_status = 404
    server.sandboxes_status = 404
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert server.setup_calls == []
    assert "This server does not run sandboxes." in res.stderr

    # 4. 404 on /sandbox-workspace + 200 on /sandboxes -> server too old, no upload.
    server = _BuildServer()
    server.workspace_status = 404
    server.sandboxes_status = 200
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert server.setup_calls == []
    assert "This server is too old for this command." in res.stderr

    # 5. whoami fails before POST /images -> no paid image build started.
    server = _BuildServer()
    server.whoami_status = 503
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert server.image_calls == []


def test_build_reports_running_billed_build_on_ambiguous_start_or_wait_refusal(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reports running paid build on ambiguous start or wait refusal, not 402."""
    folder = tmp_path / "app"
    _write_setup_folder(folder)

    # 1. 503 after POST /images was accepted reports build may run & re-run to follow.
    server = _BuildServer()
    server.image_start_error = (503, "gateway timeout")
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert len(server.image_calls) == 1
    assert "billed for builder time" in res.stderr
    assert "run the same command again to follow it" in res.stderr
    assert "if it has already finished" not in res.stderr

    # 2. Dropped connection during POST /images reports the same refusal.
    server = _BuildServer()
    server.image_start_raise = httpx.RemoteProtocolError("connection dropped")
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert "connection dropped" in res.stderr
    assert "billed for builder time" in res.stderr
    assert "run the same command again to follow it" in res.stderr
    assert "if it has already finished" not in res.stderr

    # 3. 200 missing 'id' (InvalidResponse) reports the same refusal.
    server = _BuildServer()
    server.image_start_error = (200, "not-an-id")
    orig = server.__call__

    def bad_start_json(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images") and request.method == "POST":
            return httpx.Response(200, json={})
        return orig(request)

    _mock_http(monkeypatch, bad_start_json)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert "billed for builder time" in res.stderr
    assert "run the same command again to follow it" in res.stderr
    assert "if it has already finished" not in res.stderr

    # 4. 402 on POST /images keeps exit 3 without billing/running sentence.
    server = _BuildServer()
    server.image_start_error = (402, "no credit left")
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 3
    assert "no credit left" in res.stderr
    assert "billed for builder time" not in res.stderr
    assert "follow it" not in res.stderr

    # 5. Terminal refusal during _wait_live after start names the running build id.
    server = _BuildServer()
    server.stream_steps = [
        httpx.Response(
            200, content=_sse_body(("ready", [f"sandboxes:{server.user_id}"]))
        )
    ]
    server.get_setup_status = 404
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", str(folder)])
    assert res.exit_code == 2
    assert server.image_id in res.stderr
    assert "keeps running" in res.stderr
    assert "billed for builder time" in res.stderr
    assert "no such setup" in res.stderr


def test_build_pull_ambiguous_start_warns_finished_build_rebuilds(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With --pull, ambiguous start warns that re-running after finish bills again."""
    folder = tmp_path / "app"
    _write_setup_folder(folder)
    expected = (
        "the build may be running on the server and is billed for builder time, "
        "run the same command again to follow it; "
        "if it has already finished, that starts and bills another build"
    )

    server = _BuildServer()
    server.image_start_error = (503, "gateway timeout")
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", "--pull", str(folder)])
    assert res.exit_code == 2
    assert server.image_calls == [{"revision_id": server.revision_id, "pull": True}]
    assert expected in res.stderr

    server = _BuildServer()
    server.image_start_raise = httpx.RemoteProtocolError("connection dropped")
    _mock_http(monkeypatch, server)
    res = CliRunner().invoke(app, ["sandbox", "build", "--pull", str(folder)])
    assert res.exit_code == 2
    assert server.image_calls == [{"revision_id": server.revision_id, "pull": True}]
    assert expected in res.stderr

    server = _BuildServer()
    orig = server.__call__

    def bad_start_json(request: httpx.Request) -> httpx.Response:
        """Return 200 without an image id to trigger InvalidResponse."""
        if request.url.path.endswith("/images") and request.method == "POST":
            return httpx.Response(200, json={})
        return orig(request)

    _mock_http(monkeypatch, bad_start_json)
    res = CliRunner().invoke(app, ["sandbox", "build", "--pull", str(folder)])
    assert res.exit_code == 2
    assert expected in res.stderr


SANDBOX = "55555555-5555-4555-8555-555555555555"
KEYED = (
    '[sandbox]\nname="my-team"\nsize="large"\n'
    '[sandbox.access]\nsecrets=["OPENAI_API_KEY","GH_TOKEN"]\n'
)
_LAUNCH_KEYS = {"setup_id", "revision_id", "size", "disk_gb", "stop_after", "name"}
_LAUNCH_KEYS |= {"prompt", "network", "privileged", "secrets", "mcp", "tailnet"}
_LAUNCH_KEYS |= {"repo", "branch", "on_timeout", "github_app"}


class _LaunchServer(_BuildServer):
    """The build stand-in plus the secret and sandbox routes."""

    def __init__(self) -> None:
        """Start in a personal workspace with a launch that becomes ready."""
        super().__init__()
        self.entries: list[dict[str, Any]] = []
        self.launch: httpx.Response | BaseException | None = None
        self.launch_calls: list[dict[str, Any]] = []
        self.rows: list[dict[str, Any]] = []
        self.after_list: list[dict[str, Any]] = []
        self.reads: list[dict[str, Any] | httpx.Response] = []
        self.accept_carry_in = True
        self.carry_in: httpx.Response | BaseException | None = None
        self.carry_in_calls: list[tuple[bytes, str | None]] = []
        self.start: httpx.Response | None = None
        self.starts: list[str] = []
        self.paths: list[str] = []
        self.ended_rows: list[dict[str, Any]] = []

    def row(self, state: str = "starting", **changes: Any) -> dict[str, Any]:
        """One sandbox row, one hour long, not yet ready unless a change says so."""
        now = datetime(2030, 1, 2, 13, 10, tzinfo=UTC)
        row = _sandbox_row(
            sandbox_id=SANDBOX, state=state, expires_at=now + timedelta(hours=1)
        )
        changes.setdefault("ready_at", None)
        return {**row, "created_at": now.isoformat(), **changes}

    def ready(self) -> dict[str, Any]:
        """A running row whose start command is ready."""
        return self.row("running", ready_at=datetime.now(UTC).isoformat())

    def _wake(self) -> httpx.Response:
        """One live connection that wakes its reader once."""
        subject = f"sandboxes:{self.user_id}"
        return httpx.Response(200, content=_sse_body(("ready", [subject])))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Serve the launch routes, refusing unknown launch fields like the server."""
        path = request.url.path.removeprefix("/api/ge")
        self.paths.append(f"{request.method} {path}")
        if self.after_list and len(self.paths) > 1:
            self.rows = self.after_list
            self.after_list = []
        if path == "/sandbox-secrets":
            assert request.url.params["organization_id"] == ORG
            return httpx.Response(200, json={"presets": {}, "entries": self.entries})
        if path == "/sandboxes" and request.method == "POST":
            body = json.loads(request.content)
            allowed = _LAUNCH_KEYS | (
                {"wait_for_carry_in"} if self.accept_carry_in else set()
            )
            if set(body) - allowed:
                return httpx.Response(422, json={"detail": "extra field"})
            self.launch_calls.append(body)
            if isinstance(self.launch, BaseException):
                raise self.launch
            return self.launch or httpx.Response(201, json=self.row())
        if path == f"/sandboxes/{SANDBOX}/carry-in" and request.method == "POST":
            self.carry_in_calls.append(
                (request.read(), request.headers.get("content-type"))
            )
            if isinstance(self.carry_in, BaseException):
                raise self.carry_in
            return self.carry_in or httpx.Response(204)
        if path == "/sandboxes":
            rows = (
                [*self.rows, *self.ended_rows]
                if request.url.params.get("ended")
                else self.rows
            )
            return httpx.Response(200, json=rows)
        if path == f"/sandboxes/{SANDBOX}/start" and request.method == "POST":
            self.starts.append(path)
            # The server answers once the row runs, and a stop keeps ready_at.
            return self.start or httpx.Response(202, json=self.ready())
        if path == f"/sandboxes/{SANDBOX}":
            step = self.reads.pop(0) if self.reads else self.ready()
            if isinstance(step, httpx.Response):
                return step
            return httpx.Response(200, json=step)
        if path == "/live/stream" and not self.stream_steps:
            return self._wake()
        return super().__call__(request)


def _launch_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml: str = MINIMAL
) -> tuple[Path, _LaunchServer]:
    """A setup folder and a stand-in wired to the client."""
    folder = tmp_path / "app"
    _write_setup_folder(folder, toml)
    server = _LaunchServer()
    _mock_http(monkeypatch, server)
    return folder, server


def _key(name: str, owner: str, *, selected: bool = True) -> dict[str, Any]:
    """One entry of the secrets preview."""
    return {"name": name, "owner_key": owner, "selected": selected, "source": "sandbox"}


def test_create_own_key_in_organization_without_terminal_builds_nothing(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A personal key is named and every `--secret` printed before anything is sent."""
    folder, server = _launch_setup(tmp_path, monkeypatch, KEYED)
    server.workspace = {"organization_id": ORG, "name": "Acme"}
    server.entries = [
        _key("OPENAI_API_KEY", "user:user-1"),
        _key("GH_TOKEN", f"org_member:{ORG}"),
        _key("GH_TOKEN", "user:user-1", selected=False),
    ]
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)
    res = CliRunner().invoke(app, ["sandbox", "create", str(folder)])
    assert res.exit_code == 2, res.output
    assert (
        "OPENAI_API_KEY: Members of Acme can use this while the sandbox runs."
        in res.stderr
    )
    assert "GH_TOKEN:" not in res.stderr
    assert "--secret OPENAI_API_KEY --secret GH_TOKEN" in res.stderr
    assert server.setup_calls == server.image_calls == server.launch_calls == []


def _fake_ssh(monkeypatch: pytest.MonkeyPatch, code: int = 0) -> list[str]:
    """Record the sandbox ids a shell is opened for, ending with *code*."""
    opened: list[str] = []

    def _run(sandbox_id: str, command: list[str], **_: Any) -> int:
        """Stand in for `ssh`."""
        assert command == []
        opened.append(sandbox_id)
        return code

    monkeypatch.setattr(_sandbox_ssh, "run", _run)
    return opened


def test_create_and_run_from_folder_never_send_pull(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`create` and `run` keep today's body with no `pull` field."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "create", str(folder)])
    assert res.exit_code == 0, res.output
    res = CliRunner().invoke(app, ["sandbox", "run", str(folder)])
    assert res.exit_code == 0, res.output
    assert server.image_calls == [{"revision_id": server.revision_id}] * 2


def test_run_sends_github_app_option_too(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run` from a folder sends the same connected-repository launch field."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    _fake_ssh(monkeypatch)
    res = CliRunner().invoke(
        app,
        [
            "sandbox",
            "run",
            str(folder),
            "--github-app-source",
            SOURCE,
            "--github-app-scope",
            "write",
        ],
    )
    assert res.exit_code == 0, res.output
    ids = {"setup_id": server.setup_id, "revision_id": server.revision_id}
    assert server.launch_calls == [
        ids | {"github_app": {"source_id": SOURCE, "scope": "write"}}
    ]


@pytest.mark.parametrize(
    "flags",
    [
        "--github-app-scope write",
        "--github-app-source not-a-uuid",
        f"--github-app-source {SOURCE} --github-app-scope admin",
    ],
)
def test_run_refuses_bad_github_app_option_before_any_call(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: str,
) -> None:
    """A bad option on `run` fails before listing or launching a sandbox."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team", *flags.split()])
    assert res.exit_code == 2, res.output
    assert server.paths == []


def test_run_existing_name_notes_github_app_options_unused(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running name uses no launch options and says so."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    server.rows = [server.ready()]
    _fake_ssh(monkeypatch)
    res = CliRunner().invoke(
        app,
        ["sandbox", "run", "my-team", "--github-app-source", SOURCE],
    )
    assert res.exit_code == 0, res.output
    assert "the options are not used" in res.stderr
    assert server.launch_calls == []


def test_create_builds_launches_once_and_prints_ssh(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Free questions come first, only the ids are sent, and the SSH line comes last."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    server.reads = [server.row(), server.row("running"), server.ready()]
    subject = f"sandboxes:{server.user_id}"
    server.stream_steps = [
        server._wake(),
        httpx.Response(
            200,
            content=_sse_body(
                ("ready", [subject]), ("message", [subject]), ("message", [subject])
            ),
        ),
    ]
    res = CliRunner().invoke(app, ["sandbox", "create", str(folder)])
    assert res.exit_code == 0, res.output
    assert server.paths[:4] == [
        "GET /identity/current",
        "GET /sandbox-workspace",
        "POST /sandbox-setups",
        f"POST /sandbox-setups/{server.setup_id}/images",
    ]
    assert server.launch_calls == [
        {"setup_id": server.setup_id, "revision_id": server.revision_id}
    ]
    assert server.paths.count(f"GET /sandboxes/{SANDBOX}") == 3
    said = res.stdout.splitlines()
    assert "Secrets" not in res.stdout
    assert said[1].startswith("A blank start.command opens an idle shell")
    assert said[3:] == [
        f"Image    ready ({server.image_id})",
        "Repo     my-org/my-project, branch main",
        "Sandbox  my-team  large (8 vCPU, 16 GB memory, 100 GB disk, linux/amd64)",
        "Price    $0.40 per hour; estimated compute until expiry about $0.40 "
        "(at least 60 seconds; saving is charged too; the build and outbound "
        "traffic are extra)",
        "Expires  2030-01-02 14:10 UTC (in 1h 0m)",
        "Starting ... ready",
        f"ssh {SANDBOX}.sandbox",
    ]


@pytest.mark.parametrize(
    ("sent", "said"),
    [
        ({"data_price_micros_per_gib": 123_400}, ["$0.1234 per GiB sent"]),
        ({"data_price_micros_per_gib": 0}, ["$0.00 per GiB sent"]),
        ({"data_price_micros_per_gib": None}, []),
        ({}, []),
    ],
)
def test_the_price_of_sent_data_is_said_under_the_price(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    sent: dict[str, int | None],
    said: list[str],
) -> None:
    """At a launch and on `inspect`. A server that sends no price gets no line."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    row = server.row() | sent
    server.launch, server.reads = httpx.Response(201, json=row), [server.ready()]
    created = CliRunner().invoke(app, ["sandbox", "create", str(folder)])
    assert created.exit_code == 0, created.output

    def answer(_request: httpx.Request) -> httpx.Response:
        """Answer each read with the same sandbox."""
        return httpx.Response(200, json=row)

    _mock_http(monkeypatch, answer)
    shown = CliRunner().invoke(app, ["sandbox", "inspect", SANDBOX])
    assert shown.exit_code == 0, shown.output
    for result in (created, shown):
        lines = [
            re.split(r"  +", line, maxsplit=1) for line in result.stdout.splitlines()
        ]
        labels = [line[0] for line in lines]
        assert [line[1] for line in lines if line[0] == "Data"] == said
        if said:
            assert labels.index("Data") == labels.index("Price") + 1


@pytest.mark.parametrize(
    ("flags", "sent"),
    [
        (
            "--name n --type small --ttl 2h --prompt hi --repo o/r --branch b "
            "--secret A --secret B --static-mcp m --network open --privileged",
            {
                "name": "n",
                "size": "small",
                "stop_after": "2h",
                "prompt": "hi",
                "repo": "o/r",
                "branch": "b",
                "secrets": ["A", "B"],
                "mcp": ["m"],
                "network": "open",
                "privileged": True,
            },
        ),
        ("--no-privileged", {"privileged": False}),
        ("--on-timeout stop", {"on_timeout": "stop"}),
        ("--on-timeout delete", {"on_timeout": "delete"}),
        # Taken by the server, though the file itself could not say either.
        ("--name My_Team", {"name": "My_Team"}),
        ("--branch ghp_" + "a1B2" * 9, {"branch": "ghp_" + "a1B2" * 9}),
        (
            f"--github-app-source {SOURCE}",
            {"github_app": {"source_id": SOURCE, "scope": "read"}},
        ),
        (
            f"--github-app-source {SOURCE} --github-app-scope write",
            {"github_app": {"source_id": SOURCE, "scope": "write"}},
        ),
    ],
)
def test_create_sends_only_the_options_given(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: str,
    sent: dict[str, Any],
) -> None:
    """Each option reaches the launch under its body key; the rest is not sent."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "create", str(folder), *flags.split()])
    assert res.exit_code == 0, res.output
    ids = {"setup_id": server.setup_id, "revision_id": server.revision_id}
    assert server.launch_calls == [ids | sent]


@pytest.mark.parametrize(
    "flags",
    [
        "--ttl 1d",
        "--type huge",
        "--network invalid",
        "--repo nodir",
        "--on-timeout pause",
        "--github-app-scope write",
        "--github-app-source not-a-uuid",
        f"--github-app-source {SOURCE} --github-app-scope admin",
    ],
)
def test_create_refuses_a_bad_option_before_any_call(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch, flags: str
) -> None:
    """A value the launch would refuse costs no build first."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "create", str(folder), *flags.split()])
    assert res.exit_code == 2, res.output
    assert server.paths == []


@pytest.mark.parametrize(
    "lost",
    [
        httpx.ReadTimeout("timed out"),
        httpx.Response(500, json={"detail": "boom"}),
        httpx.Response(201, content=b"<html>"),
    ],
)
def test_create_never_sends_a_lost_launch_again(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    lost: httpx.Response | BaseException,
) -> None:
    """The person is told where to look, and no second sandbox is paid for."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    server.launch = lost
    res = CliRunner().invoke(app, ["sandbox", "create", str(folder)])
    assert res.exit_code == 2, res.output
    assert len(server.launch_calls) == 1
    assert "may be running, check `se sandbox ls`" in res.stderr


@pytest.mark.parametrize(
    ("row", "code", "said"),
    [
        (
            {"state": "running", "error": "The start command failed."},
            1,
            f"still runs and costs money. Delete it with `se sandbox rm {SANDBOX}`",
        ),
        (
            {"state": "failed", "error": "No machine."},
            1,
            "did not start: No machine.",
        ),
        (
            {"state": "ended", "end_reason": "deleted_by_user"},
            1,
            "did not start: deleted by user",
        ),
        ({"state": "saving"}, 1, "did not start: it is saving its files"),
        (
            {"state": "ended", "end_reason": "done", "ready_at": "2030-01-02T13:11Z"},
            0,
            "my-team ended: done",
        ),
        ({"state": "stopped"}, 0, "my-team is stopped."),
    ],
)
def test_create_start_outcomes_exit_code_and_json(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    row: dict[str, Any],
    code: int,
    said: str,
) -> None:
    """Every end of a start says why, offers no SSH and still prints its row."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    server.reads = [server.row(**row)]
    res = CliRunner().invoke(app, ["sandbox", "create", "--json", str(folder)])
    assert res.exit_code == code, res.output
    assert said in res.stderr
    answer = json.loads(res.stdout)
    assert answer["state"] == row["state"] and "ssh" not in answer
    assert {"sandbox_id", "name", "ready_at", "error", "end_reason"} <= set(answer)


def test_create_json_names_ssh_and_refusal_while_waiting_says_it_may_run(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reachable row carries `ssh`; a lost row is printed with how to delete it."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "create", "--json", str(folder)])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["ssh"] == f"{SANDBOX}.sandbox"

    server.reads = [httpx.Response(404, json={"detail": "no such sandbox"})]
    res = CliRunner().invoke(app, ["sandbox", "create", "--json", str(folder)])
    assert res.exit_code == 2, res.output
    assert "no such sandbox; my-team may still be running" in res.stderr
    assert f"`se sandbox rm {SANDBOX}`" in res.stderr
    assert json.loads(res.stdout)["state"] == "starting"


def test_create_prints_commands_that_pick_out_the_new_sandbox(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second `my-team` can appear mid-build, so no earlier list clears the name."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    create = ["sandbox", "create", str(folder)]

    def _twin_during_build(request: httpx.Request) -> httpx.Response:
        """Nothing is listed as a create starts; both rows are once it builds."""
        if request.url.path.endswith("/sandbox-workspace"):
            server.rows = []
        elif request.url.path.endswith("/images"):
            server.rows = [_sandbox_row(), server.row()]
        return server(request)

    _mock_http(monkeypatch, _twin_during_build)

    def _picks_new(said: str, pattern: str) -> None:
        """The CLI's own lookup takes what was printed to the new sandbox."""
        printed = re.search(pattern, said, re.MULTILINE)
        assert printed, said
        assert find(printed[1], rows=server.rows)["sandbox_id"] == SANDBOX

    rm = r"`se sandbox rm (\S+)`"
    _picks_new(CliRunner().invoke(app, create).stdout, r"^ssh (\S+)$")
    res = CliRunner().invoke(app, [*create, "--json"])
    _picks_new(json.loads(res.stdout)["ssh"], "(.+)")
    # A start that fails, then a follow that fails, then Ctrl-C during the wait.
    server.reads = [server.row("running", error="The start command failed.")]
    _picks_new(CliRunner().invoke(app, create).stderr, rm)
    server.reads = [httpx.Response(404, json={"detail": "no such sandbox"})]
    _picks_new(CliRunner().invoke(app, create).stderr, rm)
    server.stream_steps = [server._wake(), KeyboardInterrupt()]
    _picks_new(CliRunner().invoke(app, create).stderr, rm)


@pytest.mark.parametrize("disk", ["", "disk_gb=60\n"])
def test_create_type_is_not_held_to_the_disk_of_the_files_size(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch, disk: str
) -> None:
    """No disk is sent, so the file's, written or default, cannot refuse `--type`."""
    small = '[sandbox]\nname="my-team"\nsize="small"\n' + disk
    folder, server = _launch_setup(tmp_path, monkeypatch, small)
    res = CliRunner().invoke(app, ["sandbox", "create", str(folder), "--type", "large"])
    assert res.exit_code == 0, res.output
    assert server.launch_calls[0]["size"] == "large"


@pytest.mark.parametrize(
    ("manifest", "flags", "line"),
    [
        ("se.toml", [], "Secrets  OPENAI_API_KEY, GH_TOKEN (from se.toml)"),
        ("ge.toml", [], "Secrets  OPENAI_API_KEY, GH_TOKEN (from ge.toml)"),
        ("se.toml", ["--secret", "A"], "Secrets  A"),
    ],
)
def test_create_names_the_secrets_before_the_build(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest: str,
    flags: list[str],
    line: str,
) -> None:
    """The person sees which keys the sandbox gets, and where the list came from."""
    folder, _server = _launch_setup(tmp_path, monkeypatch, KEYED)
    (folder / "se.toml").rename(folder / manifest)
    create = ["sandbox", "create", str(folder), *flags]
    said = CliRunner().invoke(app, create).stdout.splitlines()
    assert line in said, said
    assert said.index(line) < min(i for i, s in enumerate(said) if "Setup" in s)
    res = CliRunner().invoke(app, [*create, "--json"])
    assert line in res.stderr.splitlines() and "Secrets" not in res.stdout


def test_create_failed_build_launches_nothing(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed image exits 1 with the server's sentence."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    failed = {"id": server.image_id, "state": "failed", "error": "bad step"}
    server.image_states = [failed | {"lines": []}]
    res = CliRunner().invoke(app, ["sandbox", "create", str(folder)])
    assert res.exit_code == 1, res.output
    assert "error: bad step" in res.stderr
    assert server.launch_calls == []


@pytest.mark.parametrize(
    ("stage", "said"),
    [
        ("before the build", "Nothing was started."),
        ("during the launch", "The sandbox may be running; check `se sandbox ls`."),
        ("while waiting", "my-team keeps running and costs money"),
    ],
)
def test_create_ctrl_c_says_what_is_running(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    said: str,
) -> None:
    """The note moves along as the money starts."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    if stage == "before the build":

        def _interrupt(*_: Any) -> None:
            """Ctrl-C before anything is sent."""
            raise KeyboardInterrupt

        monkeypatch.setattr("ge_cli._sandbox._workspace", _interrupt)
    elif stage == "during the launch":
        server.launch = KeyboardInterrupt()
    else:
        server.stream_steps = [server._wake(), KeyboardInterrupt()]
    res = CliRunner().invoke(app, ["sandbox", "create", str(folder)])
    assert res.exit_code == 130, res.output
    assert said in res.stderr


@pytest.mark.parametrize(
    ("typed", "flags", "asked", "launched"),
    [
        ("y\n", [], 1, 1),
        ("n\n", [], 1, 0),
        ("", ["--secret", "OPENAI_API_KEY"], 0, 1),
    ],
)
def test_create_asks_once_about_own_keys_on_a_terminal(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    typed: str,
    flags: list[str],
    asked: int,
    launched: int,
) -> None:
    """One question for every own key; a key named with `--secret` is not asked."""
    folder, server = _launch_setup(tmp_path, monkeypatch, KEYED)
    server.workspace = {"organization_id": ORG, "name": "Acme"}
    server.entries = [
        _key("OPENAI_API_KEY", "user:user-1"),
        _key("GH_TOKEN", "user:user-1"),
    ]
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    res = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), *flags], input=typed
    )
    assert res.stderr.count("Use your own keys? [y/N]") == asked, res.output
    assert len(server.launch_calls) == len(server.image_calls) == launched
    assert res.exit_code == (0 if launched else 2)
    if launched:
        assert server.setup_calls[0]["params"] == {"organization_id": ORG}


def test_run_running_name_opens_its_shell_and_launches_nothing(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shell's exit code is `run`'s, and a running name costs nothing new."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    server.rows = [server.ready()]
    opened = _fake_ssh(monkeypatch, code=7)
    res = CliRunner().invoke(app, ["sandbox", "run", "My-Team.sandbox"])
    assert res.exit_code == 7, res.output
    assert opened == [SANDBOX]
    assert server.paths == ["GET /sandboxes"]
    assert res.stderr == ""

    (tmp_path / "my-team").mkdir()
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team", "--ttl", "2h"])
    assert res.exit_code == 7, res.output
    assert opened == [SANDBOX, SANDBOX]
    assert "my-team is running; the options are not used" in res.stderr
    assert "the options are not used" in res.stderr
    assert "to start from the folder, write ./my-team" in res.stderr
    assert server.launch_calls == []

    server.rows = [server.row()]
    (tmp_path / "my-team").rmdir()
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team"])
    assert res.exit_code == 2, res.output
    assert "my-team is starting" in res.stderr
    assert server.launch_calls == []


@pytest.mark.parametrize(
    ("error", "code", "said", "shells"),
    [
        (None, 2, "my-team is starting", []),
        ("The start command failed.", 0, "The start command failed.", [SANDBOX]),
    ],
)
def test_run_running_name_that_is_not_ready(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: str | None,
    code: int,
    said: str,
    shells: list[str],
) -> None:
    """Still starting opens nothing; an error is printed and the owner is let in."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    server.rows = [server.row("running", error=error)]
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team"])
    assert res.exit_code == code, res.output
    assert said in res.stderr
    assert "./my-team" not in res.stderr
    assert opened == shells and server.launch_calls == []


@pytest.mark.parametrize(
    ("state", "said"),
    [("starting", "starting"), ("running", "starting"), ("saving", "saving")],
)
def test_run_name_of_a_live_sandbox_leaves_its_folder_alone(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    said: str,
) -> None:
    """A folder named like a live sandbox needs `./NAME`: nothing is launched."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    shutil.copytree(folder, tmp_path / "my-team")
    server.rows = [server.row(state)]
    _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team"])
    assert res.exit_code == 2, res.output
    hint = "to start another from the folder, write ./my-team"
    assert f"my-team is {said}; {hint}" in res.stderr
    assert server.paths == ["GET /sandboxes"]


def _wakes(server: _LaunchServer, times: int) -> None:
    """A live stream that wakes its reader *times* times."""
    subject = f"sandboxes:{server.user_id}"
    events = [("ready", [subject]), *([("message", [subject])] * (times - 1))]
    server.stream_steps = [httpx.Response(200, content=_sse_body(*events))]


def test_run_of_a_stopped_name_starts_that_one_and_opens_it(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopped name is started once and opened; a second one is never launched."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped"), server.row("resuming"), server.ready()]
    _wakes(server, 2)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX]
    assert server.starts == [f"/sandboxes/{SANDBOX}/start"]
    assert server.launch_calls == []


def test_run_of_a_stopping_name_waits_and_starts_it_once(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start is refused while stopping, so it is sent once the row has stopped."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopping")]
    server.reads = [server.row("stopping"), server.row("stopped")]
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX]
    assert server.starts == [f"/sandboxes/{SANDBOX}/start"]
    assert "Starting" not in res.output


def test_a_teammates_stopping_sandbox_is_not_followed(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A teammate's notices never arrive, so a stopping row of theirs exits 2."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopping", user_id="alice")]
    server.reads = [server.row("stopping", user_id="alice")]
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "stopping" in res.stderr
    assert opened == []
    assert not any("/live/stream" in path for path in server.paths)


def test_a_start_that_answers_ready_opens_the_shell_without_following(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The start answers once the row runs, so a ready one needs no stream."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped")]
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX]
    assert server.starts == [f"/sandboxes/{SANDBOX}/start"]
    assert not any("/live/stream" in path for path in server.paths)
    assert "Starting" not in res.output


def test_run_of_a_stopped_name_refused_for_credit_exits_3(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 402 ends the command before a shell, and launches nothing."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped")]
    server.start = httpx.Response(402, json={"detail": "No credit."})
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team"])
    assert res.exit_code == 3, res.output
    assert "No credit." in res.stderr
    assert opened == [] and server.launch_calls == []


def test_run_does_not_follow_a_name_that_was_replaced(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The id is fixed at the list read, so a newer row of that name is not opened."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped"), server.row("resuming"), server.ready()]
    _wakes(server, 2)
    server.after_list = [server.ready(), server.row("stopped", sandbox_id=SECOND)]
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX]
    assert server.starts == [f"/sandboxes/{SANDBOX}/start"]


def test_run_detach_of_a_stopped_name_starts_it_without_a_shell(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--detach` starts the stopped sandbox and prints the outcome, no shell."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped"), server.ready()]
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == []
    assert server.starts == [f"/sandboxes/{SANDBOX}/start"]
    assert f"ssh {SANDBOX}.sandbox" in res.stdout

    _write_setup_folder(tmp_path / "my-team")
    monkeypatch.chdir(tmp_path)
    server.rows = [server.ready()]
    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == []
    assert len(server.launch_calls) == 1


def test_run_detach_json_of_a_stopped_name_prints_the_row(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--json` with `--detach` prints the row and no text."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped"), server.ready()]
    _wakes(server, 1)
    _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "--json", "my-team"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["sandbox_id"] == SANDBOX
    assert res.stdout.strip().startswith("{")
    assert "Starting" not in res.stdout


def test_run_of_a_stopped_name_says_the_options_are_not_used(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopped name drops the options with a word, and never says it is running."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "my-team").mkdir()
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped"), server.ready()]
    _wakes(server, 1)
    _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team", "--type", "large"])
    assert res.exit_code == 0, res.output
    assert "the options are not used" in res.stderr
    assert "to start from the folder, write ./my-team" in res.stderr
    assert "is running" not in res.stderr

    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped"), server.ready()]
    _wakes(server, 1)
    res = CliRunner().invoke(
        app, ["sandbox", "run", "-d", "my-team", "--type", "large"]
    )
    assert res.exit_code == 0, res.output
    assert "the options are not used" in res.stderr
    assert "is running" not in res.stderr


def test_attach_of_a_running_sandbox_with_an_error_opens_its_shell(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error is printed and the shell opens, as `run` and `ssh` do."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("running", error="The start command failed.")]
    failed = server.row("running", error="The start command failed.")
    server.reads = [failed, failed]
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 0, res.output
    assert "The start command failed." in res.output
    assert opened == [SANDBOX]


def test_attach_follows_a_sandbox_that_is_still_starting(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row that is still starting is followed until it is ready, then opened."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("starting")]
    server.reads = [server.row("starting"), server.ready()]
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX]
    assert server.starts == []

    server.rows = [server.row("saving")]
    server.reads = [server.row("saving")]
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "saving" in res.stderr
    assert opened == [SANDBOX]


def test_a_folder_keeps_its_name_after_an_earlier_sandbox_ended(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ended namesake is hidden, so `run` of the folder launches another."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    shutil.copytree(folder, tmp_path / "my-team")
    server.rows = []
    server.ended_rows = [server.row("ended", end_reason="time_up")]
    _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "my-team"])
    assert res.exit_code == 0, res.output
    assert len(server.launch_calls) == 1


def test_attach_with_a_live_and_an_ended_namesake_opens_the_live_one(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live row wins over an ended one of the same name."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.ready()]
    server.ended_rows = [server.row("ended", end_reason="time_up", sandbox_id=SECOND)]
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX]


def test_a_start_with_no_setup_result_is_followed_on_ones_own(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopped before set-up finished: the start's bare row is followed, then opened."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped"), server.ready()]
    server.start = httpx.Response(202, json=server.row("running", ready_at=None))
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX]
    assert any("/live/stream" in path for path in server.paths)

    server.rows = [server.row("stopped", user_id="alice")]
    server.reads = [server.row("stopped", user_id="alice")]
    server.start = httpx.Response(
        202, json=server.row("running", ready_at=None, user_id="alice")
    )
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "starting" in res.stderr
    assert opened == [SANDBOX]


def test_a_start_that_is_followed_to_a_failure_opens_no_shell(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A starting row that fails while followed exits 2 and is not opened."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("starting")]
    failed = server.row("failed", error="The machine never came up.")
    server.reads = [server.row("starting"), failed]
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "has ended" in res.stderr
    assert opened == []


def test_detach_of_a_teammates_unsettled_start_prints_it(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A teammate's start with no setup result is printed, with no delete advice."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped", user_id="alice")]
    server.reads = [server.row("stopped", user_id="alice")]
    bare = server.row("running", ready_at=None, user_id="alice")
    server.start = httpx.Response(202, json=bare)
    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "my-team"])
    assert res.exit_code == 0, res.output
    assert "is starting" in res.stderr
    assert "sandbox rm" not in res.stderr and "sandbox stop" not in res.stderr


def test_attach_of_two_live_sandboxes_with_one_name_refuses(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two live sandboxes of one name are refused, as `ssh` refuses them."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.ready(), server.ready() | {"sandbox_id": SECOND}]
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "several" in res.stderr
    assert opened == []


def test_attach_of_an_ended_name_says_why_it_ended(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ended row is hidden from the live list, so the lookup asks for it."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    ended = server.row("ended", end_reason="time_up")
    server.rows = []
    server.ended_rows = [ended]
    server.reads = [ended]
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "has ended" in res.stderr
    assert "time_up" in res.stderr


def test_attach_of_a_running_error_needs_no_live_stream(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running sandbox with an error is settled: no stream, and its shell opens."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    broken = server.row("running", error="The start command failed.", ready_at=None)
    server.rows = [server.row("starting")]
    server.reads = [broken]
    server.stream_steps = [httpx.Response(200, content=_sse_body(("ready", [])))]
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 0, res.output
    assert "The start command failed." in res.output
    assert opened == [SANDBOX]
    assert not any("/live/stream" in path for path in server.paths)


def test_a_stop_that_ends_while_followed_exits_2(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopping row that ends kept its ready time, and the command exits 2."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    kept = datetime.now(UTC).isoformat()
    stopping = server.row("stopping", ready_at=kept)
    ended = server.row("ended", end_reason="time_up", ready_at=kept)
    server.rows = [stopping]
    server.reads = [stopping, ended]
    _wakes(server, 1)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "has ended" in res.stderr


def test_a_start_the_stream_drops_still_names_the_sandbox(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start the server accepted is named when the stream is not enabled."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped")]
    bare = server.row("running", ready_at=None)
    server.start = httpx.Response(202, json=bare)
    server.stream_steps = [httpx.Response(200, content=_sse_body(("ready", [])))]
    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "--json", "my-team"])
    assert res.exit_code == 2, res.output
    assert json.loads(res.stdout)["sandbox_id"] == SANDBOX
    assert "may still be running" in res.stderr


def test_a_start_that_fails_while_followed_opens_no_shell(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start that answers with a failed row exits 2 and is not opened."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped")]
    failed = server.row("failed", error="The machine never came up.")
    server.start = httpx.Response(202, json=failed)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "has ended" in res.stderr
    assert opened == []


def test_attach_opens_a_stopped_sandbox_and_refuses_an_ended_one(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`attach` starts and opens a stopped one, and exits 2 for one that ended."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped"), server.ready()]
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX]
    assert server.starts == [f"/sandboxes/{SANDBOX}/start"]

    server.rows = [server.row("ended", end_reason="time_up")]
    server.reads = [server.row("ended", end_reason="time_up")]
    server.starts.clear()
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "time_up" in res.stderr
    assert opened == [SANDBOX]
    assert server.starts == []


def test_attach_follows_a_start_that_answers_resuming(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start that answers `resuming` is followed to ready, then opened."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    kept = datetime.now(UTC).isoformat()
    server.rows = [server.row("stopped", ready_at=kept)]
    server.reads = [server.row("stopped", ready_at=kept), server.ready()]
    server.start = httpx.Response(202, json=server.row("resuming", ready_at=kept))
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX]
    assert server.starts == [f"/sandboxes/{SANDBOX}/start"]
    assert any("/live/stream" in path for path in server.paths)


@pytest.mark.parametrize(
    ("final", "said"),
    [("stopped", "is stopped"), ("failed", "has ended")],
)
def test_a_resuming_start_that_settles_to_stopped_or_failed_opens_no_shell(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    final: str,
    said: str,
) -> None:
    """A followed `resuming` start that stops or fails prints why, opens nothing."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    kept = datetime.now(UTC).isoformat()
    server.rows = [server.row("stopped", ready_at=kept)]
    extra = {"error": "The machine never came up."} if final == "failed" else {}
    server.reads = [
        server.row("stopped", ready_at=kept),
        server.row(final, ready_at=kept, **extra),
    ]
    server.start = httpx.Response(202, json=server.row("resuming", ready_at=kept))
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert said in res.stderr
    assert opened == []


def test_detach_json_of_a_teammates_resuming_start_prints_the_row(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A teammate's `resuming` start prints the row with `--json`, no shell."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    kept = datetime.now(UTC).isoformat()
    server.rows = [server.row("stopped", user_id="alice", ready_at=kept)]
    server.reads = [server.row("stopped", user_id="alice", ready_at=kept)]
    bare = server.row("resuming", user_id="alice", ready_at=kept)
    server.start = httpx.Response(202, json=bare)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "--json", "my-team"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["sandbox_id"] == SANDBOX
    assert "is starting" not in res.stderr
    assert opened == []


def test_detach_json_of_a_failed_resuming_start_prints_the_row(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A followed start that fails prints the row and exits 1 under --json."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    kept = datetime.now(UTC).isoformat()
    failed = server.row("failed", ready_at=kept, error="The machine never came up.")
    server.rows = [server.row("stopped", ready_at=kept)]
    server.reads = [server.row("stopped", ready_at=kept), failed]
    server.start = httpx.Response(202, json=server.row("resuming", ready_at=kept))
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "--json", "my-team"])
    assert res.exit_code == 1, res.output
    assert json.loads(res.stdout)["sandbox_id"] == SANDBOX
    assert "did not start" in res.stderr
    assert "never came up" in res.stderr
    assert opened == []


def test_detach_json_of_a_failed_row_that_was_resuming_prints_the_row(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-existing resuming row that fails under --detach prints the row."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    kept = datetime.now(UTC).isoformat()
    failed = server.row("failed", ready_at=kept, error="The machine never came up.")
    server.rows = [server.row("resuming", ready_at=kept)]
    server.reads = [server.row("resuming", ready_at=kept), failed]
    server.start = httpx.Response(202, json=server.row("resuming", ready_at=kept))
    _wakes(server, 1)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "--json", "my-team"])
    assert res.exit_code == 1, res.output
    assert json.loads(res.stdout)["sandbox_id"] == SANDBOX
    assert "did not start" in res.stderr
    assert opened == []


def test_attach_of_a_teammates_resuming_start_names_the_start_and_ls(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A teammate's started row says the start was sent and names ls and stop."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    kept = datetime.now(UTC).isoformat()
    server.rows = [server.row("stopped", user_id="alice", ready_at=kept)]
    server.reads = [server.row("stopped", user_id="alice", ready_at=kept)]
    server.start = httpx.Response(
        202, json=server.row("resuming", user_id="alice", ready_at=kept)
    )
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "start of my-team was sent" in res.stderr
    assert "se sandbox ls" in res.stderr
    assert f"se sandbox stop {SANDBOX}" in res.stderr
    assert "sandbox rm" not in res.stderr
    assert opened == []


def test_ctrl_c_after_start_names_the_sandbox_and_emits_the_row(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C while following says the sandbox may run, emits the row."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped")]
    server.start = httpx.Response(202, json=server.row("running", ready_at=None))

    def interrupted(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("ge_cli._sandbox._follow_start", interrupted)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "--json", "my-team"])
    assert res.exit_code == 130, res.output
    assert json.loads(res.stdout)["sandbox_id"] == SANDBOX
    assert "stop" in res.stderr and f"se sandbox stop {SANDBOX}" in res.stderr
    assert "sandbox rm" not in res.stderr
    assert opened == []


def test_attach_of_an_already_resuming_sandbox_does_not_advise_delete(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-existing resuming row gets its own refusal, with no stop or rm hint."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    kept = datetime.now(UTC).isoformat()
    server.rows = [server.row("resuming", ready_at=kept)]
    server.reads = [server.row("resuming", ready_at=kept)]
    server.start = httpx.Response(202, json=server.row("resuming", ready_at=kept))
    server.stream_steps = [httpx.Response(200, content=_sse_body(("ready", [])))]
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "not enabled" in res.stderr
    assert "sandbox rm" not in res.stderr and "sandbox stop" not in res.stderr
    assert opened == []


def test_a_lost_start_answer_says_it_may_have_started(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 5xx start answer says the start may have been sent, and names ls."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped")]
    server.start = httpx.Response(
        503, json={"detail": "The start was not confirmed. Try again."}
    )
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "attach", "my-team"])
    assert res.exit_code == 2, res.output
    assert "may have been sent" in res.stderr
    assert "se sandbox ls" in res.stderr
    assert opened == []


@pytest.mark.parametrize(
    "argv",
    [
        ["sandbox", "run", "my-team"],
        ["sandbox", "run", "-d", "my-team"],
        ["sandbox", "attach", "my-team"],
    ],
)
def test_existing_sandbox_advice_names_stop_never_rm(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
) -> None:
    """Existing-sandbox run/run -d/attach never advise rm; they name stop."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped")]
    server.start = httpx.Response(202, json=server.row("running", ready_at=None))
    server.stream_steps = [httpx.Response(200, content=_sse_body(("ready", [])))]
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, argv)
    assert res.exit_code == 2, res.output
    assert "sandbox rm" not in res.output
    assert f"se sandbox stop {SANDBOX}" in res.stderr
    assert opened == []


def test_detach_of_existing_running_error_advises_stop(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing sandbox running with an error says stop, never rm."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    server.rows = [server.row("stopped")]
    server.reads = [server.row("stopped")]
    broken = server.row("running", error="The start command failed.")
    server.start = httpx.Response(202, json=broken)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "my-team"])
    assert res.exit_code == 1, res.output
    assert f"`se sandbox stop {SANDBOX}`" in res.stderr
    assert "sandbox rm" not in res.stderr
    assert opened == []


def test_run_path_creates_then_opens_the_shell_unless_detached(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run` adds a shell to `create`; `--detach` does not, and `--json` needs it."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    opened = _fake_ssh(monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "run", str(folder)])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX] and len(server.launch_calls) == 1

    res = CliRunner().invoke(app, ["sandbox", "run", "-d", "--json", str(folder)])
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX] and len(server.launch_calls) == 2

    server.reads = [server.row("running", error="The start command failed.")]
    res = CliRunner().invoke(app, ["sandbox", "run", str(folder)])
    assert res.exit_code == 1 and opened == [SANDBOX]

    argv = ["sandbox", "run", "-d", "--on-timeout", "delete", str(folder)]
    res = CliRunner().invoke(app, argv)
    assert res.exit_code == 0, res.output
    assert server.launch_calls[-1]["on_timeout"] == "delete"

    server.paths.clear()
    res = CliRunner().invoke(app, ["sandbox", "run", "--json", str(folder)])
    assert res.exit_code == 2 and server.paths == []
    assert "--detach" in res.stderr


def test_carry_in_file_inside_setup_folder_is_excluded_from_setup_archive(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unignored carry-in file (or hardlink) in folder never enters setup archive."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = folder / "inputs.tar"
    payload = b"per-launch-private-carry-in-bytes"
    carry.write_bytes(payload)
    hardlink = folder / "inputs-hardlink.tar"
    os.link(carry, hardlink)
    archives: list[bytes] = []

    def _capture(request: httpx.Request) -> httpx.Response:
        """Capture uploaded setup archives while forwarding to the launch server."""
        if request.url.path.endswith("/sandbox-setups") and request.method == "POST":
            archives.append(request.read())
        return server(request)

    _mock_http(monkeypatch, _capture)
    monkeypatch.chdir(folder)
    res = CliRunner().invoke(app, ["sandbox", "create", "--carry-in", "./inputs.tar"])
    assert res.exit_code == 0, res.output
    assert len(archives) == 1
    with tarfile.open(fileobj=io.BytesIO(archives[0]), mode="r:gz") as tar:
        names = tar.getnames()
        contents = b"".join(
            (tar.extractfile(m).read() if tar.extractfile(m) else b"")
            for m in tar.getmembers()
            if m.isfile()
        )
    assert "inputs.tar" not in names
    assert "inputs-hardlink.tar" not in names
    assert payload not in contents
    assert server.carry_in_calls == [(payload, "application/octet-stream")]

    # An excluded carry-in file inside folder also does not count against MAX_UNPACKED.
    from ge_cli_core import harness_package

    big = folder / "big-carry.bin"
    big.write_bytes(b"x" * 2048)
    monkeypatch.setattr(harness_package, "MAX_UNPACKED", 1024)
    server.carry_in_calls.clear()
    res_big = CliRunner().invoke(
        app, ["sandbox", "create", "--carry-in", "./big-carry.bin"]
    )
    assert res_big.exit_code == 0, res_big.output
    assert server.carry_in_calls == [(b"x" * 2048, "application/octet-stream")]


def test_carry_in_symlink_is_refused_before_any_call(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlink is refused, so a link to another file is never read."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    secret = tmp_path / "secret"
    secret.write_bytes(b"do-not-upload")
    link = tmp_path / "carry.link"
    link.symlink_to(secret)
    res = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", str(link)]
    )
    assert res.exit_code == 2, res.output
    assert "not a regular file" in res.stderr
    assert server.paths == []
    assert "do-not-upload" not in res.output


def test_carry_in_intermediate_symlink_is_refused_before_any_call(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlink in any parent directory component is refused before any HTTP call."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "environ"
    secret.write_bytes(b"SENSITIVE=secret-value")
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "proc").symlink_to(outside)

    # Both absolute and relative paths through the intermediate symlink must fail.
    abs_target = repo_dir / "proc" / "environ"
    res_abs = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", str(abs_target)]
    )
    assert res_abs.exit_code == 2, res_abs.output
    assert "not a regular file" in res_abs.stderr
    assert server.paths == []
    assert "secret-value" not in res_abs.output

    monkeypatch.chdir(tmp_path)
    res_rel = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", "repo/proc/environ"]
    )
    assert res_rel.exit_code == 2, res_rel.output
    assert "not a regular file" in res_rel.stderr
    assert server.paths == []
    assert "secret-value" not in res_rel.output


def test_carry_in_refuses_windows_without_o_nofollow_before_any_call(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without POSIX O_NOFOLLOW or dir_fd (Windows), refuse before any HTTP call."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    regular = tmp_path / "ok.bin"
    regular.write_bytes(b"windows-ok")

    with monkeypatch.context() as win:
        win.delattr(os, "O_NOFOLLOW", raising=False)
        res = CliRunner().invoke(
            app, ["sandbox", "create", str(folder), "--carry-in", str(regular)]
        )
    assert res.exit_code == 2, res.output
    assert "--carry-in is not supported on Windows yet" in res.stderr
    assert server.paths == []

    with monkeypatch.context() as no_dir_fd:
        no_dir_fd.setattr(os, "supports_dir_fd", set())
        res_dir = CliRunner().invoke(
            app, ["sandbox", "create", str(folder), "--carry-in", str(regular)]
        )
    assert res_dir.exit_code == 2, res_dir.output
    assert "--carry-in is not supported on Windows yet" in res_dir.stderr
    assert server.paths == []


def test_carry_in_file_is_closed_before_the_start_is_followed(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The carry-in descriptor is closed once the upload returns, before the wait."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = tmp_path / "carry.sql"
    carry.write_bytes(b"data")
    real_open = os.open

    def _open(file: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        """Remember the carry-in descriptor and open every other path normally."""
        fd = real_open(file, flags, *args, **kwargs)
        if Path(file) == carry or (file == carry.name and "dir_fd" in kwargs):
            opened.append(fd)
        return fd

    opened: list[int] = []
    monkeypatch.setattr(os, "open", _open)

    def _still_open(request: httpx.Request) -> httpx.Response:
        """Fail when the upload's descriptor is still held during the live wait."""
        if request.url.path == "/live/stream":
            assert opened
            try:
                os.fstat(opened[-1])
            except OSError:
                return server(request)
            raise AssertionError("carry-in descriptor still open during the wait")
        return server(request)

    _mock_http(monkeypatch, _still_open)
    res = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 0, res.output
    assert opened
    with pytest.raises(OSError):
        os.fstat(opened[-1])


def test_carry_in_fifo_is_refused_before_any_call(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FIFO is refused at once, so an empty one cannot hang the launch."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    target = tmp_path / "carry.fifo"
    os.mkfifo(target)
    res = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", str(target)]
    )
    assert res.exit_code == 2, res.output
    assert "not a regular file" in res.stderr
    assert server.paths == []


@pytest.mark.parametrize("kind", ["missing", "directory", "unreadable"])
def test_carry_in_bad_file_exits_2_before_any_call(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Missing, directory or unreadable `--carry-in` fails before any HTTP call."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    target = tmp_path / "carry.sql"
    if kind == "directory":
        target.mkdir()
    elif kind == "unreadable":
        target.write_bytes(b"secret")
        target.chmod(0)
        if os.geteuid() == 0:
            pytest.skip("root can read chmod 0 files")
    try:
        for cmd in (["sandbox", "create"], ["sandbox", "run", "-d"]):
            res = CliRunner().invoke(
                app, [*cmd, str(folder), "--carry-in", str(target)]
            )
            assert res.exit_code == 2, res.output
            assert "error:" in res.stderr
            assert str(target) in res.stderr
            if kind == "directory":
                assert "not a regular file" in res.stderr
            assert server.paths == []
    finally:
        if kind == "unreadable":
            target.chmod(0o600)


@pytest.mark.parametrize(
    "reply",
    [httpx.Response(204), httpx.Response(200, json={"carry_in_state": "received"})],
)
def test_create_and_run_with_carry_in_stream_before_waiting(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    reply: httpx.Response,
) -> None:
    """`--carry-in` sends `wait_for_carry_in: true` and streams bytes before wait."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = tmp_path / "carry.sql"
    payload = b"INSERT INTO events VALUES (1, 'private-marker');\n"
    carry.write_bytes(payload)
    server.carry_in = reply

    res = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 0, res.output
    assert server.launch_calls == [
        {
            "setup_id": server.setup_id,
            "revision_id": server.revision_id,
            "wait_for_carry_in": True,
        }
    ]
    assert server.carry_in_calls == [(payload, "application/octet-stream")]
    assert b"private-marker".decode() not in res.output
    launch_at = server.paths.index("POST /sandboxes")
    upload_at = server.paths.index(f"POST /sandboxes/{SANDBOX}/carry-in")
    stream_at = server.paths.index("GET /live/stream", upload_at)
    assert launch_at < upload_at < stream_at

    server.paths.clear()
    server.launch_calls.clear()
    server.carry_in_calls.clear()
    res = CliRunner().invoke(
        app, ["sandbox", "run", "-d", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 0, res.output
    assert server.launch_calls[0]["wait_for_carry_in"] is True
    assert server.carry_in_calls == [(payload, "application/octet-stream")]


def test_carry_in_omitted_keeps_launch_request_unchanged(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without `--carry-in`, `wait_for_carry_in` is absent and no upload runs."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    res = CliRunner().invoke(app, ["sandbox", "create", str(folder)])
    assert res.exit_code == 0, res.output
    assert "wait_for_carry_in" not in server.launch_calls[0]
    assert server.carry_in_calls == []


def test_run_running_name_with_carry_in_notes_unused_file(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attaching to a running sandbox ignores `--carry-in` and says it was not sent."""
    _folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = tmp_path / "carry.sql"
    carry.write_bytes(b"data")
    server.rows = [server.ready()]
    opened = _fake_ssh(monkeypatch, code=0)
    res = CliRunner().invoke(
        app, ["sandbox", "run", "my-team", "--carry-in", str(carry)]
    )
    assert res.exit_code == 0, res.output
    assert opened == [SANDBOX]
    assert "carry-in file was not sent" in res.stderr
    assert server.launch_calls == [] and server.carry_in_calls == []


def test_carry_in_older_server_refuses_unknown_field_without_upload(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server rejecting `wait_for_carry_in` prints its message, uploading nothing."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    server.accept_carry_in = False
    carry = tmp_path / "carry.sql"
    carry.write_bytes(b"data")
    res = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 2, res.output
    assert "extra field" in res.stderr
    assert server.launch_calls == [] and server.carry_in_calls == []


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(500, json={"detail": "storage down"}),
        httpx.Response(413, json={"detail": "too large"}),
        httpx.ConnectError("reset"),
    ],
)
def test_carry_in_upload_failure_names_id_wait_and_rm_without_retry_or_delete(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: httpx.Response | BaseException,
) -> None:
    """A failed upload neither retries nor deletes, and tells the user how to end it."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = tmp_path / "carry.sql"
    carry.write_bytes(b"do-not-print-this-content")
    server.carry_in = failure
    res = CliRunner().invoke(
        app, ["sandbox", "create", "--json", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 2, res.output
    assert len(server.carry_in_calls) == 1
    assert not any(p.endswith("/delete") for p in server.paths)
    assert SANDBOX in res.stderr
    assert "hour" in res.stderr
    assert f"se sandbox rm {SANDBOX}" in res.stderr
    assert "do-not-print-this-content" not in res.output
    assert json.loads(res.stdout)["sandbox_id"] == SANDBOX


def test_carry_in_ctrl_c_during_upload_names_id_wait_and_rm(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupting the upload gives the same sandbox id, wait and rm advice."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = tmp_path / "carry.sql"
    carry.write_bytes(b"data")
    server.carry_in = KeyboardInterrupt()
    res = CliRunner().invoke(
        app, ["sandbox", "create", "--json", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 130, res.output
    assert SANDBOX in res.stderr
    assert "hour" in res.stderr
    assert f"se sandbox rm {SANDBOX}" in res.stderr
    assert json.loads(res.stdout)["sandbox_id"] == SANDBOX


def test_carry_in_402_exits_3(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A carry-in upload refused for credit exits 3, like every other 402."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = tmp_path / "carry.sql"
    carry.write_bytes(b"data")
    server.carry_in = httpx.Response(402, json={"detail": "no credit"})
    res = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 3, res.output
    assert "no credit" in res.stderr
    assert "may not have arrived" in res.stderr
    assert f"se sandbox rm {SANDBOX}" in res.stderr

    res = CliRunner().invoke(
        app, ["sandbox", "create", "--json", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 3, res.output
    assert json.loads(res.stdout)["sandbox_id"] == SANDBOX


def test_carry_in_read_error_during_upload_names_the_sandbox(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read error while streaming still names the sandbox and how to end it."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = tmp_path / "carry.sql"
    carry.write_bytes(b"data")

    def _fail(handle: Any, size: int = _sandbox._CARRY_IN_CHUNK) -> bytes:
        """Break the stream once the upload starts reading."""
        raise OSError("disk went away")

    monkeypatch.setattr(_sandbox, "_read_chunk", _fail)
    res = CliRunner().invoke(
        app, ["sandbox", "create", "--json", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 2, res.output
    assert "disk went away" in res.stderr
    assert "may not have arrived" in res.stderr
    assert f"se sandbox rm {SANDBOX}" in res.stderr
    assert json.loads(res.stdout)["sandbox_id"] == SANDBOX
    # The stand-in records a path only after its body is read, so a read that
    # raises mid-upload leaves no carry-in entry. The launch is the proof.
    assert server.launch_calls


def test_carry_in_503_after_reading_body_covers_both_outcomes(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 503 after the file was read says it may have started and how to check/end."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = tmp_path / "carry.sql"
    payload = b"full-carry-in-payload"
    carry.write_bytes(payload)
    server.carry_in = httpx.Response(503, json={"detail": "gateway lost reply"})
    res = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 2, res.output
    assert server.carry_in_calls == [(payload, "application/octet-stream")]
    assert "may not have arrived" in res.stderr
    assert f"sandbox {SANDBOX} waits up to an hour" in res.stderr
    assert "fails with no charge" in res.stderr
    assert "starts and costs money" in res.stderr
    assert "se sandbox ls" in res.stderr
    assert f"se sandbox rm {SANDBOX}" in res.stderr


def test_carry_in_streams_a_file_with_no_newline_in_chunks(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file with no newline is uploaded in pieces, not read whole."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = tmp_path / "carry.bin"
    payload = b"x" * 200_000
    carry.write_bytes(payload)
    seen: list[int] = []
    real = _sandbox._read_chunk

    def _spy(handle: Any, size: int = _sandbox._CARRY_IN_CHUNK) -> bytes:
        """Record the size each read asks for."""
        seen.append(size)
        return real(handle, size)

    monkeypatch.setattr(_sandbox, "_read_chunk", _spy)
    res = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 0, res.output
    assert server.carry_in_calls == [(payload, "application/octet-stream")]
    assert seen and max(seen) <= _sandbox._CARRY_IN_CHUNK


def test_carry_in_opens_file_before_launch_and_sends_unlinked_handle(
    tmp_path: Path, sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file unlinked during build still uploads through its open descriptor."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    carry = tmp_path / "carry.sql"
    payload = b"opened-before-build"
    carry.write_bytes(payload)

    def _unlink_during_launch(request: httpx.Request) -> httpx.Response:
        """Delete the path right before responding to `POST /sandboxes`."""
        if request.url.path.endswith("/sandboxes") and request.method == "POST":
            carry.unlink()
        return server(request)

    _mock_http(monkeypatch, _unlink_during_launch)
    res = CliRunner().invoke(
        app, ["sandbox", "create", str(folder), "--carry-in", str(carry)]
    )
    assert res.exit_code == 0, res.output
    assert server.carry_in_calls == [(payload, "application/octet-stream")]


@pytest.mark.parametrize(
    ("argv", "status_path", "detail", "said"),
    [
        (["ls"], "/sandboxes", "Not Found", "does not run sandboxes"),
        (
            ["inspect", SANDBOX],
            f"/sandboxes/{SANDBOX}",
            "no such sandbox",
            "no such sandbox",
        ),
        (["create"], "/sandboxes", "no such setup", "no such setup"),
    ],
)
def test_404_keeps_the_reason_an_existing_route_writes(
    tmp_path: Path,
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    status_path: str,
    detail: str,
    said: str,
) -> None:
    """A list, an id route and a launch: only an absent route means no sandboxes."""
    folder, server = _launch_setup(tmp_path, monkeypatch)
    missing = httpx.Response(404, json={"detail": detail})
    server.launch = missing

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer 404 on the route under test, outside the launch."""
        path = request.url.path.removeprefix("/api/ge")
        if path == status_path and request.method == "GET":
            return missing
        return server(request)

    _mock_http(monkeypatch, handler)
    extra = [str(folder)] if argv == ["create"] else []
    res = CliRunner().invoke(app, ["sandbox", *argv, *extra])
    assert res.exit_code == 2, res.output
    assert said in res.stderr


KEPT = "2027-02-22 13:10 UTC"


def _stopped_row(**changes: Any) -> dict[str, Any]:
    """A stopped row: `expires_at` is the day it is kept to, and storage is charged."""
    row = _sandbox_row(
        state="stopped", expires_at=datetime(2027, 2, 22, 13, 10, tzinfo=UTC)
    )
    server = {"on_timeout": "stop", "attempt_hourly_price_micros": 20_000}
    return {**row, "keep_until": None, **server, **changes}


def _serve_moves(
    monkeypatch: pytest.MonkeyPatch, **answers: httpx.Response | BaseException
) -> list[str]:
    """Sandboxes `a` and `b`, each answering its stop or start; return the POSTs."""
    rows = [
        _sandbox_row(sandbox_id=FIRST, name="a"),
        _sandbox_row(sandbox_id=SECOND, name="b"),
    ]
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the list, and the answer kept for the sandbox a POST names."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=rows)
        posts.append(path)
        answer = answers["a" if FIRST in path else "b"]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    _mock_http(monkeypatch, handler)
    return posts


def _moved(name: str, state: str) -> httpx.Response:
    """The server's 202, with the sandbox's row."""
    return httpx.Response(202, json=_sandbox_row(name=name, state=state))


@pytest.mark.parametrize(
    ("command", "route", "state"),
    [("stop", "stop", "stopping"), ("resume", "start", "running")],
)
def test_stop_and_resume_ask_for_each_name(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    route: str,
    state: str,
) -> None:
    """`stop` posts `/stop` and `resume` posts `/start`, once a name."""
    posts = _serve_moves(monkeypatch, a=_moved("a", state), b=_moved("b", state))
    res = CliRunner().invoke(app, ["sandbox", command, "a", SECOND])
    assert res.exit_code == 0, res.output
    assert posts == [f"/sandboxes/{FIRST}/{route}", f"/sandboxes/{SECOND}/{route}"]
    assert res.stdout.splitlines() == [
        f"{command} requested; a: {state}",
        f"{command} requested; b: {state}",
    ]
    res = CliRunner().invoke(app, ["sandbox", command, "a", "b", "--json"])
    assert res.exit_code == 0, res.output
    assert [(row["name"], row["state"]) for row in json.loads(res.stdout)] == [
        ("a", state),
        ("b", state),
    ]


@pytest.mark.parametrize(
    ("first", "second", "code"), [(409, 202, 2), (402, 202, 3), (409, 402, 3)]
)
def test_stop_goes_on_past_a_refusal_and_exits_with_the_worst(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: int,
    second: int,
    code: int,
) -> None:
    """Each refusal is printed with its name, and the next sandbox is still asked."""

    def answer(name: str, status: int) -> httpx.Response:
        """A 202, or the server's sentence under *status*."""
        if status == 202:
            return _moved(name, "stopping")
        return httpx.Response(status, json={"detail": f"Sentence {status}."})

    posts = _serve_moves(monkeypatch, a=answer("a", first), b=answer("b", second))
    res = CliRunner().invoke(app, ["sandbox", "stop", "a", "b"])
    assert res.exit_code == code, res.output
    assert len(posts) == 2
    assert f"error: a: Sentence {first}." in res.stderr
    if second == 202:
        assert res.stdout == "stop requested; b: stopping\n"
    else:
        assert f"error: b: Sentence {second}." in res.stderr


def test_stop_of_an_unknown_name_still_stops_the_others(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name that matches nothing costs the other names nothing."""
    posts = _serve_moves(monkeypatch, b=_moved("b", "stopping"))
    res = CliRunner().invoke(app, ["sandbox", "stop", "nope", "b"])
    assert res.exit_code == 2, res.output
    assert "no sandbox named nope" in res.stderr
    assert posts == [f"/sandboxes/{SECOND}/stop"]


@pytest.mark.parametrize(
    ("status", "detail"), [(404, "Not Found"), (405, "Method Not Allowed")]
)
def test_resume_on_a_server_without_the_route_says_so_once(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch, status: int, detail: str
) -> None:
    """The route is the server's, so one sentence stands for every name."""
    old = httpx.Response(status, json={"detail": detail})
    posts = _serve_moves(monkeypatch, a=old, b=old)
    res = CliRunner().invoke(app, ["sandbox", "resume", "a", "b"])
    assert res.exit_code == 2, res.output
    assert res.stderr == "error: This server cannot stop or resume sandboxes.\n"
    assert posts == [f"/sandboxes/{FIRST}/start"]


def test_stop_of_a_sandbox_the_server_lost_keeps_its_sentence(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 404 for the sandbox is the server's own, and the next name is asked."""
    gone = httpx.Response(404, json={"detail": "no such sandbox"})
    posts = _serve_moves(monkeypatch, a=gone, b=gone)
    res = CliRunner().invoke(app, ["sandbox", "stop", "a", "b"])
    assert res.exit_code == 2, res.output
    assert "error: a: no such sandbox" in res.stderr
    assert "error: b: no such sandbox" in res.stderr
    assert len(posts) == 2


@pytest.mark.parametrize(
    "lost",
    [
        httpx.ReadTimeout("timed out"),
        httpx.Response(500, json={"detail": "boom"}),
        httpx.Response(202, content=b"<html>"),
    ],
)
def test_a_lost_resume_says_where_to_look(
    sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    lost: httpx.Response | BaseException,
) -> None:
    """A resume that may have landed charges, so the person is told where to look."""
    _serve_moves(monkeypatch, a=lost)
    res = CliRunner().invoke(app, ["sandbox", "resume", "a"])
    assert res.exit_code == 2, res.output
    assert "may have been resumed, check `se sandbox ls`" in res.stderr


def test_stop_and_resume_help_say_what_is_kept_and_charged() -> None:
    """The help names what a stop keeps, its cost and the several-name exit codes."""

    def said(command: str) -> str:
        """The command's help without its wrapping."""
        res = CliRunner().invoke(app, ["sandbox", command, "--help"])
        assert res.exit_code == 0, res.output
        return " ".join(res.output.replace("\u2502", " ").split())

    stop = said("stop")
    for words in ("memory and disk are kept", "still costs a little"):
        assert words in stop
    assert "stay stopped; exit 3" in stop and "else 2 if any failed" in stop
    assert "memory and disk" in said("resume")


def test_a_stopped_sandbox_is_shown_paused_kept_and_at_its_stopped_price(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ls`, `inspect` and `ttl` print the server's facts for a stopped one."""
    row = _stopped_row()

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the list and the one sandbox."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandboxes":
            return httpx.Response(200, json=[row])
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        return httpx.Response(200, json=row)

    _mock_http(monkeypatch, handler)
    res = CliRunner().invoke(app, ["sandbox", "ls"])
    assert res.exit_code == 0, res.output
    header, line = res.stdout.splitlines()
    assert "AT EXPIRY" in header
    assert re.split(r"  +", line)[1:] == [
        "stopped",
        "large",
        "0.02",
        f"paused, kept until {KEPT}",
        "stop",
        "you",
    ]

    res = CliRunner().invoke(app, ["sandbox", "inspect", "my-team"])
    assert res.exit_code == 0, res.output
    shown = dict(re.split(r"  +", line, maxsplit=1) for line in res.stdout.splitlines())
    assert (shown["State"], shown["Price"]) == ("stopped", "$0.02 per hour")
    assert (shown["Clock"], shown["Kept until"]) == ("paused", KEPT)
    assert shown["At expiry"] == "stop"
    assert "Expires" not in shown and "Latest expiry" not in shown

    res = CliRunner().invoke(app, ["sandbox", "ttl", "my-team"])
    assert res.exit_code == 0, res.output
    assert res.stdout.splitlines() == [
        "State stopped",
        f"Clock paused; kept until {KEPT}",
        "At expiry stop",
    ]


@pytest.mark.parametrize("state", ["stopping", "resuming"])
def test_ttl_names_a_sandbox_on_its_way_to_or_from_stopped(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Both still have an expiry, and the state says why it cannot be used yet."""
    row = _stopped_row(state=state, on_timeout="delete")

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the list and the one sandbox."""
        path = request.url.path.removeprefix("/api/ge")
        return httpx.Response(200, json=[row] if path == "/sandboxes" else row)

    _mock_http(monkeypatch, handler)
    res = CliRunner().invoke(app, ["sandbox", "ttl", "my-team"])
    assert res.exit_code == 0, res.output
    first, expires, last = res.stdout.splitlines()
    assert (first, last) == (f"State {state}", "At expiry delete")
    assert expires.startswith(f"Expires {KEPT} (")


def test_a_server_that_sends_no_action_adds_no_line(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without `on_timeout`, `ls` has no column and `inspect` and `ttl` no line."""
    row = _sandbox_row()

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the list and the one sandbox."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        return httpx.Response(200, json=[row] if path == "/sandboxes" else row)

    _mock_http(monkeypatch, handler)
    for argv in (["ls"], ["inspect", "my-team"], ["ttl", "my-team"]):
        res = CliRunner().invoke(app, ["sandbox", *argv])
        assert res.exit_code == 0, res.output
        assert "AT EXPIRY" not in res.stdout and "At expiry" not in res.stdout
        assert "State stopped" not in res.stdout and "Clock" not in res.stdout
