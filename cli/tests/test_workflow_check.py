"""`se workflow status --check` and the run page `status` prints."""

# ruff: noqa: F811 (fixtures imported from sibling tests are taken as parameters)

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest
from test_workflow_codex import LEAD, Codex, codex  # noqa: F401
from test_workflow_settings import (  # noqa: F401
    ENV_KEY,
    ENV_URL,
    INLINE,
    URL,
    WORKFLOW,
    _message,
    calls,
    settings,
)
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli._workflow_cli import WORKFLOW_CLIS
from ge_cli._workflow_upload import upload
from ge_cli.main import app

ON = {
    "id": "live-traces@live-traces",
    "version": "0.1.2",
    "scope": "user",
    "enabled": True,
    "projectEnabled": False,
}


def _run_id(run: str) -> str:
    """The ID the fake server gives *run*, so no two runs share a page."""
    return str(uuid5(NAMESPACE_URL, run))


def _page(run: str) -> str:
    """The line `status` prints for *run* on the site of the fixtures' address."""
    site = f"https://example.test/tasks/workflows/{WORKFLOW}"
    return f"Run page: {site}/runs/{_run_id(run)} (run {run})\n"


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Answer the check with `status`, and each batch with its run's own ID."""
    seen = SimpleNamespace(status=200, requests=[], lost=False, held=None)

    def handle(request: httpx.Request) -> httpx.Response:
        """Acknowledge what the CLI sent."""
        seen.requests.append(request)
        if request.method == "GET":
            body = {"workflow_id": WORKFLOW, "name": "Nightly"}
            return httpx.Response(seen.status, json=body)
        sent = json.loads(request.content)
        if seen.lost:
            raise httpx.ReadError("reply lost")
        step = sent["steps"][-1]["step_id"] if sent["steps"] else 0
        batch, step = seen.held or (sent.get("batch", 0), step)
        return httpx.Response(
            200,
            json={
                "run_id": _run_id(sent["run"]),
                "stored": not seen.held,
                "last_batch": batch,
                "last_step_id": step,
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    return seen


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Stand in for `claude plugin list --json`, as Claude Code 2.1.354 prints it."""
    seen = SimpleNamespace(plugins=[ON], path="/opt/claude", failure=None, calls=[])

    def run(args, **options):
        """Answer with the listing, as the command's piped output."""
        seen.calls.append((args, options))
        if seen.failure:
            raise seen.failure
        return subprocess.CompletedProcess(args, 0, json.dumps(seen.plugins))

    monkeypatch.setattr(shutil, "which", lambda name: seen.path)
    monkeypatch.setattr(subprocess, "run", run)
    return seen


def _status(*extra: str, cli: str | None = "claude-code"):
    """Run `se workflow status`."""
    chosen = ["--cli", cli] if cli else []
    return CliRunner().invoke(app, ["workflow", "status", *chosen, *extra])


def _send(settings: Path, session: str) -> dict[str, str]:
    """Send one turn of a Claude *session* through the real hook path."""
    path = settings.parent / "projects" / "-project" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_message("hello", settings.stat().st_ctime + 1))
    event = dict(session_id=session, hook_event_name="Stop", transcript_path=str(path))
    upload(event)
    return event


def test_status_check_reports_a_refused_key(
    settings: Path, server: SimpleNamespace, claude: SimpleNamespace
) -> None:
    """A key the server refuses fails the command, without printing the key."""
    server.status = 401
    result = _status("--check")
    assert result.exit_code == 1, result.output
    assert "Server check: failed: The workflow API key was not accepted" in (
        result.output
    )
    assert INLINE not in result.output


def test_status_check_passes(
    settings: Path, server: SimpleNamespace, claude: SimpleNamespace
) -> None:
    """A good key and an enabled plugin exit 0, after the one call `connect` makes."""
    result = _status("--check")
    assert result.exit_code == 0, result.output
    assert "Hooks (claude-code): installed\n" in result.output
    assert 'Server check: ok, workflow "Nightly"\n' in result.output
    [request] = server.requests
    assert (request.method, str(request.url)) == (
        "GET",
        f"{URL}/workflows/{WORKFLOW}",
    )
    assert request.headers["Authorization"] == f"Bearer {INLINE}"
    [(args, options)] = claude.calls
    assert args == ["/opt/claude", "plugin", "list", "--json"]
    assert options["timeout"] == 30 and options["stdin"] == subprocess.DEVNULL
    assert INLINE not in result.output


@pytest.mark.parametrize(
    ("status", "code", "line"),
    [(200, 0, 'ok, workflow "Nightly"'), (403, 1, "failed: The workflow is missing")],
)
def test_status_check_uses_the_environment_pair(
    settings: Path,
    server: SimpleNamespace,
    claude: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    code: int,
    line: str,
) -> None:
    """The variables' key is asked about at the variables' address."""
    monkeypatch.setenv("SE_WORKFLOW_KEY", ENV_KEY)
    monkeypatch.setenv("SE_WORKFLOW_URL", ENV_URL)
    server.status = status
    result = _status("--check")
    assert result.exit_code == code, result.output
    assert f"Server check: {line}" in result.output
    [request] = server.requests
    assert str(request.url) == f"{ENV_URL}/workflows/{WORKFLOW}"
    assert request.headers["Authorization"] == f"Bearer {ENV_KEY}"
    assert ENV_KEY not in result.output


def test_status_check_with_nothing_to_ask_with(
    settings: Path, server: SimpleNamespace, claude: SimpleNamespace
) -> None:
    """Without a key the check says why sending is off, and calls no server."""
    settings.write_text(
        json.dumps(dict(enabled=True, workflow_id=WORKFLOW, api_url=URL))
    )
    result = _status("--check")
    assert result.exit_code == 1, result.output
    assert "Server check: failed: no key\n" in result.output
    assert server.requests == []


def test_plain_status_asks_nothing(
    settings: Path, server: SimpleNamespace, claude: SimpleNamespace
) -> None:
    """Without `--check`, status stays offline and runs no other program."""
    result = _status()
    assert result.exit_code == 0, result.output
    assert server.requests == [] and claude.calls == []
    assert "Server check" not in result.output and "Hooks" not in result.output
    assert "Run page: none yet\n" in result.output


@pytest.mark.parametrize(
    ("change", "line"),
    [
        (
            {"plugins": [ON | {"enabled": False}]},
            "installed but not enabled here: /plugin enable live-traces@live-traces",
        ),
        (
            {"plugins": [{"id": "other@market", "enabled": True}]},
            "not installed: /plugin marketplace add standard-envs/live-traces, "
            "then /plugin install live-traces",
        ),
        ({"path": None}, "not checked: claude not found"),
        (
            {"failure": subprocess.TimeoutExpired("claude", 30)},
            "not checked: claude did not answer",
        ),
        (
            {"failure": subprocess.CalledProcessError(1, "claude")},
            "not checked: claude plugin list failed",
        ),
    ],
)
def test_status_check_without_the_claude_plugin(
    settings: Path,
    server: SimpleNamespace,
    claude: SimpleNamespace,
    change: dict,
    line: str,
) -> None:
    """Every state but an enabled plugin fails, and says which it is."""
    vars(claude).update(change)
    result = _status("--check")
    assert result.exit_code == 1, result.output
    assert f"Hooks (claude-code): {line}\n" in result.output


@pytest.mark.parametrize("cli", ["codex", "antigravity", "pi", "grok"])
def test_hooks_check_follows_the_hook_file(
    settings: Path, monkeypatch: pytest.MonkeyPatch, cli: str
) -> None:
    """Missing, current, laid out anew, stale and unreadable files each say so."""
    for name in ("PI_CODING_AGENT_DIR", "GROK_HOME"):
        monkeypatch.delenv(name, raising=False)
    row = WORKFLOW_CLIS[cli]
    command = f"se workflow connect <workflow-id> --cli {cli}"
    missing = (False, f"not installed: run {command}")
    assert row.check_hooks(row) == missing
    path, content = row.add_hooks()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    assert row.check_hooks(row) == (True, f"installed. {row.approval}")
    if path.suffix == ".json":
        path.write_text(json.dumps(json.loads(content)))
        assert row.check_hooks(row)[0]
    path.write_text(content.replace(sys.executable, "/old/python"))
    assert row.check_hooks(row) == (
        False,
        f"differ from what this se installs: run {command} again",
    )
    if path.suffix == ".json":
        path.write_text("{ broken")
        assert row.check_hooks(row) == (False, f"{path} is not valid JSON")


def test_antigravity_hooks_switched_off(settings: Path) -> None:
    """A current Antigravity hook that the user switched off does not pass."""
    row = WORKFLOW_CLIS["antigravity"]
    path, content = row.add_hooks()
    hooks = json.loads(content)
    hooks["standardenvs-workflow"]["enabled"] = False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(hooks))
    assert row.check_hooks(row) == (False, f"installed but switched off in {path}")


@pytest.mark.parametrize("installed", [True, False])
def test_status_check_without_cli_needs_one_cli(
    settings: Path,
    server: SimpleNamespace,
    claude: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    installed: bool,
) -> None:
    """All five are listed, and one of them installed is enough."""
    for name in ("PI_CODING_AGENT_DIR", "GROK_HOME"):
        monkeypatch.delenv(name, raising=False)
    claude.plugins = []
    if installed:
        path, content = WORKFLOW_CLIS["codex"].add_hooks()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    result = _status("--check", cli=None)
    assert result.exit_code == (0 if installed else 1), result.output
    for name in WORKFLOW_CLIS:
        assert f"Hooks ({name}): " in result.output


def test_status_prints_the_page_of_the_last_batch(
    settings: Path, server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page is the last batch's or the named run's, on the site, in its lane."""
    _send(settings, "first")
    _send(settings, "second")
    assert _page("second") in _status().output
    monkeypatch.setenv("SE_WORKFLOW_RUN", "first")
    assert _page("first") in _status().output
    monkeypatch.setenv("SE_WORKFLOW_LANE", "empty")
    assert "Run page: none yet\n" in _status().output
    monkeypatch.delenv("SE_WORKFLOW_RUN")
    assert "Run page: none yet\n" in _status().output
    monkeypatch.delenv("SE_WORKFLOW_LANE")
    keyless = dict(enabled=True, workflow_id=WORKFLOW, api_url=URL)
    settings.write_text(json.dumps(keyless))
    assert "Run page: none yet\n" in _status().output


def test_run_page_is_none_yet_without_a_stored_run_id(
    settings: Path, calls: list[httpx.Request]
) -> None:
    """State from a reply with no run ID, as an older `se` leaves it, has no page."""
    _send(settings, "first")
    assert calls
    assert "Run page: none yet\n" in _status().output


def test_run_page_follows_the_shells_session(
    settings: Path, server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shell that names its session gets that session's page, not the newer one."""
    _send(settings, "mine")
    _send(settings, "theirs")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "mine")
    assert _page("mine") in _status().output


def test_run_page_is_never_another_sessions(
    codex: Codex, server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shell whose sessions sent nothing gets no page, not the one open run."""
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    codex.turn(path, "ask", "answer")
    codex.hook("Stop", path)
    monkeypatch.setenv("CODEX_THREAD_ID", "mine")
    assert "Run page: none yet\n" in _status(cli=None).output
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "also-mine")
    result = _status(cli=None)
    assert "Run page: none yet\n" in result.output, result.output


def test_run_page_of_a_shared_codex_session(
    codex: Codex,
    server: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared Codex hooks ignore `SE_WORKFLOW_RUN`, which `status` here still reads."""
    path = codex.file(LEAD)
    codex.open(path, LEAD)
    codex.turn(path, "ask", "answer")
    codex.hook("Stop", path)
    monkeypatch.setenv("SE_WORKFLOW_RUN", "other")
    monkeypatch.setenv("CODEX_THREAD_ID", LEAD)
    result = _status(cli="codex")
    # This fixture signs in outside the `/api/ge` bridge, so the path stays.
    assert _page(LEAD).replace(".test/", ".test/api/") in result.output, result.output
    monkeypatch.delenv("CODEX_THREAD_ID")
    result = _status(cli="codex")
    assert "Run page: none yet\n" in result.output, result.output


@pytest.mark.parametrize("named", [False, True])
def test_status_links_a_run_whose_only_reply_was_to_a_recovery(
    settings: Path,
    server: SimpleNamespace,
    claude: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    named: bool,
) -> None:
    """A history reset asks after a lost batch, and no later batch may follow."""
    if named:
        monkeypatch.setenv("SE_WORKFLOW_RUN", "lost")
    server.lost = True
    event = _send(settings, "lost")
    server.lost, server.held = False, (1, 1)
    settings.chmod(0o600)  # any edit of the file resets the history, as `status` asks
    upload(event)
    asked = json.loads(server.requests[-1].content)
    assert (asked["batch"], asked["steps"]) == (1, [])
    output = _status().output
    assert _page("lost") in output
    assert "Last batch: 1 at " in output
    assert "Last error: none" in output


@pytest.mark.parametrize(
    "name,value",
    [("https_proxy", "ftp://proxy.invalid:1"), ("SSL_CERT_FILE", "/nonexistent.pem")],
)
def test_status_check_fails_when_no_http_client_can_be_made(
    settings: Path,
    claude: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
) -> None:
    """A proxy or certificate variable httpx refuses is a failed check, not a crash."""
    monkeypatch.setenv(name, value)
    result = _status("--check")
    assert result.exit_code == 1, result.output
    assert "Server check: failed: Could not reach " in result.output
    assert "Last error: none\n" in result.output
