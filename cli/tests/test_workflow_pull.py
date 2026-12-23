"""Download saved workflow folders with made-up manifests and files."""

import hashlib
import json
import os
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli._workflow_pull import pull_run
from ge_cli.main import app

URL = "https://example.test/workflows/one/runs/two/files"
NAME = "atif/codex/session.json"


def _manifest(content: bytes) -> bytes:
    """Make a saved-run manifest in the worker's emitted shape."""
    return json.dumps(
        {
            "lane": "review",
            "folder": "2026-12-22-120000-12345678",
            "seats": [
                {
                    "sessions": [
                        {"atif": NAME, "sha256": hashlib.sha256(content).hexdigest()}
                    ]
                }
            ],
        }
    ).encode()


def _client(monkeypatch: pytest.MonkeyPatch, handler: object) -> None:
    """Use one in-memory transport for the real download code."""
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )


def test_pull_writes_verified_files_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manifest and exact ATIF bytes land in their saved lane and folder."""
    content = b'{"steps":[]}'
    raw = _manifest(content)

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve the requested made-up manifest or ATIF."""
        return httpx.Response(
            200, content=raw if request.url.path.endswith("run.json") else content
        )

    _client(monkeypatch, respond)
    target = pull_run(URL, "made-up-key", tmp_path)
    assert target == tmp_path / "review/2026-12-22-120000-12345678"
    assert (target / "run.json").read_bytes() == raw
    assert (target / NAME).read_bytes() == content
    assert not (target / "live").exists()


def test_pull_creates_private_files_without_changing_existing_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New folders and files are private under a typical umask."""
    _client(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            content=_manifest(b"safe")
            if request.url.path.endswith("run.json")
            else b"safe",
        ),
    )
    tmp_path.chmod(0o755)
    root = tmp_path / "new-parent" / "new-root"
    existing_root = tmp_path / "existing-root"
    existing_root.mkdir(mode=0o755)
    existing_root.chmod(0o755)
    previous = os.umask(0o022)
    try:
        target = pull_run(URL, "made-up-key", root)
        existing_target = pull_run(URL, "made-up-key", existing_root)
    finally:
        os.umask(previous)
    assert tmp_path.stat().st_mode & 0o777 == 0o755
    assert existing_root.stat().st_mode & 0o777 == 0o755
    assert (existing_root / "review").stat().st_mode & 0o777 == 0o700
    assert existing_target.stat().st_mode & 0o777 == 0o700
    for directory in (
        root.parent,
        root,
        root / "review",
        target,
        target / "atif",
        target / "atif/codex",
    ):
        assert directory.stat().st_mode & 0o777 == 0o700
    assert (target / NAME).stat().st_mode & 0o777 == 0o600
    assert (target / "run.json").stat().st_mode & 0o777 == 0o600


@pytest.fixture
def connected_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """Connect the CLI to a workflow with a saved run."""
    workflow = "12345678-1234-4234-8234-123456789abc"
    run = "12345678-1234-4234-8234-123456789abd"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok"))
    monkeypatch.delenv("SE_WORKFLOW_ID", raising=False)
    project = tmp_path / ".se"
    project.mkdir()
    (project / "workflow.json").write_text(json.dumps({"workflow_id": workflow}))
    _push.save_login(_push.Login(url="https://example.test", key="login-key"))
    key = state.key_path(workflow)
    key.parent.mkdir(parents=True)
    key.write_text("workflow-key")
    return workflow, run


@pytest.mark.parametrize("refused", ["run.json", NAME])
def test_pull_command_reports_credit_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    connected_run: tuple[str, str],
    refused: str,
) -> None:
    """A refusal at either request explains how to replenish credit."""
    _, run = connected_run

    def respond(request: httpx.Request) -> httpx.Response:
        """Refuse either the manifest or its named file."""
        if request.url.path.endswith(refused):
            return httpx.Response(402)
        return httpx.Response(200, content=_manifest(b"safe"))

    _client(monkeypatch, respond)
    root = tmp_path / "runs"
    result = CliRunner().invoke(app, ["workflow", "pull", run, "--root", str(root)])
    assert result.exit_code == 1
    assert "no prepaid credit left" in result.output
    assert "Settings → Charges" in result.output
    assert not (root / "review/2026-12-22-120000-12345678").exists()


def test_pull_command_uses_project_workflow_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, connected_run: tuple[str, str]
) -> None:
    """The CLI sends its connected workflow key to the saved-run route."""
    workflow, run = connected_run
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Return a saved manifest and the file it names."""
        requests.append(request)
        return httpx.Response(
            200,
            content=_manifest(b"safe")
            if request.url.path.endswith("run.json")
            else b"safe",
        )

    _client(monkeypatch, respond)
    result = CliRunner().invoke(
        app, ["workflow", "pull", run, "--root", str(tmp_path / "runs")]
    )
    assert result.exit_code == 0, result.output
    assert all(
        request.headers["Authorization"] == "Bearer workflow-key"
        for request in requests
    )
    assert requests[0].url.path == f"/workflows/{workflow}/runs/{run}/files/run.json"
    assert (
        tmp_path / "runs/review/2026-12-22-120000-12345678" / NAME
    ).read_bytes() == b"safe"


def test_pull_preserves_percent_encoded_session_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server receives the literal encoded filename the saver wrote."""
    name = "atif/codex/dot%2Espace%20percent%25.json"
    raw = _manifest(b"safe").replace(NAME.encode(), name.encode())
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record decoded request paths and return the saved fixture."""
        paths.append(request.url.path)
        return httpx.Response(
            200, content=raw if request.url.path.endswith("run.json") else b"safe"
        )

    _client(monkeypatch, respond)
    target = pull_run(URL, "made-up-key", tmp_path)
    assert paths[-1].endswith(name)
    assert (target / name).read_bytes() == b"safe"


@pytest.mark.parametrize("failure", ["missing", "mismatch"])
def test_pull_refreshes_manifest_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A missing or changed file restarts against the newly saved manifest."""
    manifests = [_manifest(b"old"), _manifest(b"new")]
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Change the file and manifest between the two reads."""
        calls.append(request.url.path)
        if request.url.path.endswith("run.json"):
            return httpx.Response(
                200,
                content=manifests[sum(path.endswith("run.json") for path in calls) - 1],
            )
        if len(calls) == 2 and failure == "missing":
            return httpx.Response(404)
        return httpx.Response(200, content=b"new")

    _client(monkeypatch, respond)
    target = pull_run(URL, "made-up-key", tmp_path)
    assert (target / NAME).read_bytes() == b"new"
    assert (target / "run.json").read_bytes() == manifests[1]
    assert len(calls) == 4


@pytest.mark.parametrize(
    "failures",
    [("missing", "mismatch"), ("mismatch", "missing"), ("mismatch", "mismatch")],
)
def test_pull_stops_after_one_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failures: tuple[str, str]
) -> None:
    """Two different failures still get only one manifest refresh."""
    reads = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """Return two incompatible saves without a third attempt."""
        nonlocal reads
        if request.url.path.endswith("run.json"):
            return httpx.Response(200, content=_manifest(b"expected"))
        cause = failures[reads]
        reads += 1
        return (
            httpx.Response(404)
            if cause == "missing"
            else httpx.Response(200, content=b"different")
        )

    _client(monkeypatch, respond)
    with pytest.raises(_push.PushRefused, match="being saved again"):
        pull_run(URL, "made-up-key", tmp_path)
    assert reads == 2
    assert not (tmp_path / "review/2026-12-22-120000-12345678").exists()


def test_pull_rejects_malformed_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A truncated manifest cannot publish a run or trigger file downloads."""
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve a manifest missing its final brace."""
        calls.append(request.url.path)
        return httpx.Response(200, content=_manifest(b"safe")[:-1])

    _client(monkeypatch, respond)
    with pytest.raises(_push.PushRefused, match="invalid saved run manifest"):
        pull_run(URL, "made-up-key", tmp_path)
    assert calls == ["/workflows/one/runs/two/files/run.json"]
    assert not list(tmp_path.iterdir())


def test_pull_rejects_unsafe_paths_and_existing_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manifest cannot escape staging or replace an existing run."""
    raw = _manifest(b"safe").replace(NAME.encode(), b"../escape.json")
    _client(monkeypatch, lambda request: httpx.Response(200, content=raw))
    with pytest.raises(_push.PushRefused):
        pull_run(URL, "made-up-key", tmp_path)
    assert not (tmp_path / "escape.json").exists()

    destination = tmp_path / "review/2026-12-22-120000-12345678"
    destination.mkdir(parents=True)
    (destination / "keep").write_text("existing")
    _client(
        monkeypatch, lambda request: httpx.Response(200, content=_manifest(b"safe"))
    )
    with pytest.raises(_push.PushRefused, match="move it away"):
        pull_run(URL, "made-up-key", tmp_path)
    assert (destination / "keep").read_text() == "existing"


@pytest.mark.parametrize("detail", ["run has not ended", "run not saved"])
def test_pull_reports_run_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detail: str
) -> None:
    """An open or unsaved run reports the server's distinct status."""
    _client(monkeypatch, lambda request: httpx.Response(409, json={"detail": detail}))
    with pytest.raises(_push.PushRefused, match=detail):
        pull_run(URL, "made-up-key", tmp_path)
    assert not list(tmp_path.iterdir())
