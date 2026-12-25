"""A workflow is connected by its name, and saved by the ID the server gives."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from click.testing import Result
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli import _workflow_state as state
from ge_cli.main import app

URL = "https://example.test/api/ge"
MINE = "12345678-1234-4234-8234-123456789abc"
SHARED = "22345678-1234-4234-8234-123456789abc"
NAME = "Rex Agent Teams"


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Two people's workflows of one name, of which the key opens only one."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    _push.save_login(_push.Login(url=URL, key="login-token"))
    folders = [
        {"folder_id": MINE, "name": NAME},
        {"folder_id": SHARED, "name": NAME},
        {"folder_id": SHARED, "name": "Other"},
    ]
    mine = httpx.Response(200, json={"workflow_id": MINE, "name": NAME})
    listed = httpx.Response(200, json=folders)
    seen = SimpleNamespace(folders=listed, mine=mine, requests=[])

    def answer(request: httpx.Request) -> httpx.Response:
        """List the workflows, and open only the one the key belongs to."""
        seen.requests.append(request)
        if request.url.path.endswith("/trace-folders"):
            return seen.folders
        if request.url.path.endswith(f"/workflows/{MINE}"):
            return seen.mine
        return httpx.Response(403)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(answer))
    )
    return seen


def _connect(workflow: str, *extra: str) -> Result:
    """Run `se workflow connect` with the key on standard input."""
    command = ["workflow", "connect", workflow, "--key-stdin", *extra]
    return CliRunner().invoke(app, command, input="workflow-key")


def _saved(tmp_path: Path) -> dict[str, str]:
    """The project's saved connection."""
    return json.loads((tmp_path / ".se" / "workflow.json").read_text())


@pytest.mark.parametrize("turned", [False, True])
def test_a_name_connects_the_workflow_its_key_opens(
    tmp_path: Path, server: SimpleNamespace, turned: bool
) -> None:
    """A workflow of the same name that someone shared is passed over, in any order."""
    if turned:
        folders = server.folders.json()[::-1]
        server.folders = httpx.Response(200, json=folders)
    result = _connect(f" {NAME} ", "--lane", "mac")
    assert result.exit_code == 0, result.output
    assert f"Connected workflow {NAME} ({MINE}) at {URL}" in result.output
    assert _saved(tmp_path) == {"workflow_id": MINE, "lane": "mac"}
    assert state.key_path(MINE).read_text() == "workflow-key"
    assert not state.key_path(SHARED).exists()
    listing = server.requests[0]
    assert (listing.method, str(listing.url)) == ("GET", f"{URL}/trace-folders")
    assert listing.headers["Authorization"] == "Bearer workflow-key"


def test_a_name_sets_every_projects_default(
    tmp_path: Path, server: SimpleNamespace
) -> None:
    """A CLI's own settings file keeps the ID too."""
    result = _connect(NAME, "--all-projects", "--cli", "claude-code")
    assert result.exit_code == 0, result.output
    data = json.loads((tmp_path / "claude" / "standardenvs.json").read_text())
    assert (data["workflow_id"], data["api_url"]) == (MINE, URL)


def test_a_name_connects_with_the_environments_key_and_address(
    tmp_path: Path, server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A machine with no login looks the name up where its variables point."""
    monkeypatch.setenv(state.KEY_VARIABLE, "environment-key")
    monkeypatch.setenv(state.URL_VARIABLE, "https://other.test/api/ge/")
    result = CliRunner().invoke(app, ["workflow", "connect", NAME])
    assert result.exit_code == 0, result.output
    assert _saved(tmp_path) == {"workflow_id": MINE}
    listing = server.requests[0]
    assert str(listing.url) == "https://other.test/api/ge/trace-folders"
    assert listing.headers["Authorization"] == "Bearer environment-key"


def test_an_id_connects_without_a_lookup(
    tmp_path: Path, server: SimpleNamespace
) -> None:
    """What worked before asks the server for nothing more."""
    result = _connect(MINE)
    assert result.exit_code == 0, result.output
    assert _saved(tmp_path) == {"workflow_id": MINE}
    assert [request.url.path for request in server.requests] == [
        f"/api/ge/workflows/{MINE}"
    ]


@pytest.mark.parametrize(
    ("workflow", "answer", "message"),
    [
        ("Rex", None, 'No workflow named "Rex"'),
        ("Other", None, "the key does not match it"),
        (NAME, httpx.Response(401), "key was not accepted"),
        (NAME, httpx.Response(404), "not a Standard Environments API"),
        (NAME, httpx.Response(200, html="<html>"), "not a Standard Environments API"),
        (NAME, httpx.Response(200, json={}), "not a Standard Environments API"),
        (NAME, httpx.Response(200, json=[1, {}]), "not a Standard Environments API"),
        (NAME, httpx.Response(503), "HTTP 503"),
        *(
            (NAME, httpx.Response(200, json=[row]), "not a Standard Environments API")
            for row in (
                {"name": NAME},
                {"name": NAME, "folder_id": None},
                {"name": NAME, "folder_id": 7},
                {"name": NAME, "folder_id": "no-id"},
            )
        ),
    ],
)
def test_a_name_that_cannot_be_connected_saves_nothing(
    tmp_path: Path,
    server: SimpleNamespace,
    workflow: str,
    answer: httpx.Response | None,
    message: str,
) -> None:
    """The refusal says why, in one line and without the key."""
    if answer:
        server.folders = answer
    result = _connect(workflow)
    assert result.exit_code == 1, result.output
    assert message in result.stderr
    assert len(result.output.splitlines()) == 1
    assert "workflow-key" not in result.output
    assert not (tmp_path / ".se").exists()
    assert not state.key_path(MINE).exists()


def test_a_failed_check_is_not_taken_for_another_workflows_key(
    server: SimpleNamespace,
) -> None:
    """With two workflows of one name, a server error on the first is what is said."""
    server.mine = httpx.Response(503)
    result = _connect(NAME)
    assert result.exit_code == 1, result.output
    assert "HTTP 503" in result.stderr
    assert not any(r.url.path.endswith(SHARED) for r in server.requests)


def test_a_blank_name_is_refused_before_the_key(server: SimpleNamespace) -> None:
    """An empty setting never reaches the server."""
    result = _connect("  ")
    assert result.exit_code == 2, result.output
    assert "name or ID" in result.output
    assert not server.requests
