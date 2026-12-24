"""Local sandbox checks, discovery and management commands."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push, _sandbox_ssh
from ge_cli.main import app

MINIMAL = '[sandbox]\nname="build"\nsize="large"\n'
FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"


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
    for word in ("linux/amd64", "ARM", "idle shell", "CMD", "disk_gb", "100", "true"):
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


def test_rm_requires_force_without_tty_and_never_promises_save(
    sandbox_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Require `--force` off-TTY, warn files are not saved, and send empty POST."""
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
    assert "not saved" in res_notty.output.lower()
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
    assert "Files in it are not saved" in res_no.output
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
    assert "Files in it are not saved" in res_tty_json_no.stderr

    res_tty_json_yes = CliRunner().invoke(
        app, ["sandbox", "rm", "box", "--json"], input="y\n"
    )
    assert res_tty_json_yes.exit_code == 0
    assert res_tty_json_yes.stdout.startswith("{")
    assert json.loads(res_tty_json_yes.stdout) == row
    assert "Files in it are not saved" in res_tty_json_yes.stderr

    monkeypatch.setattr(_sandbox, "_is_tty", lambda: False)
    res_force = CliRunner().invoke(app, ["sandbox", "rm", "-f", "box", "--json"])
    assert res_force.exit_code == 0, res_force.output
    assert json.loads(res_force.output) == row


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
