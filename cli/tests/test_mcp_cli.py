"""The MCP CLI uses the admin gzip route and restores the catalogue archive."""

from __future__ import annotations

import hashlib

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _mcp, _push
from ge_cli_core.harness_package import pack, unpack


def test_push_and_pull_round_trip(tmp_path, monkeypatch):
    """Push sends the metadata query and pull restores the same source."""
    folder = tmp_path / "weather"
    folder.mkdir()
    (folder / "server.py").write_text("print('weather')\n")
    captured: list[bytes] = []

    def request(request: httpx.Request) -> httpx.Response:
        """Serve the admin push, the server's metadata and the archive pull."""
        assert request.headers["authorization"] == "Bearer fixture"
        if request.method == "POST":
            assert request.url.path.endswith("/mcp-catalog/servers")
            assert request.url.params["name"] == "weather"
            assert request.url.params["group"] == "atlas"
            captured.append(request.content)
            return httpx.Response(
                201,
                json={"slug": "atlas-weather", "digest": "sha256:" + "a" * 64},
            )
        digest = "sha256:" + hashlib.sha256(captured[0]).hexdigest()
        if request.url.path.endswith("/mcp-catalog/atlas-weather"):
            return httpx.Response(200, json={"slug": "atlas-weather", "digest": digest})
        assert request.url.path.endswith("/mcp-catalog/atlas-weather/archive")
        assert request.url.params["revision"] == digest
        return httpx.Response(200, content=captured[0])

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "fixture")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(request))
    )
    runner = CliRunner()
    pushed = runner.invoke(
        _mcp.app,
        [
            "push",
            str(folder),
            "--name",
            "weather",
            "--group",
            "atlas",
            "--language",
            "python",
            "--transport",
            "stdio",
        ],
    )
    assert pushed.exit_code == 0, pushed.output
    assert "Pushed atlas-weather" in pushed.output
    destination = tmp_path / "download"
    pulled = runner.invoke(_mcp.app, ["pull", "atlas-weather", str(destination)])
    assert pulled.exit_code == 0, pulled.output
    assert (
        unpack(pack({"server.py": b"print('weather')\n"}))["server.py"]
        == (destination / "server.py").read_bytes()
    )


def test_push_reports_a_refusal(tmp_path, monkeypatch):
    """A 422 from the server becomes the CLI's readable refusal."""
    (tmp_path / "server.py").write_text("print(1)\n")
    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "fixture")
    )
    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(422, json={"detail": "nope"})
            )
        ),
    )
    result = CliRunner().invoke(
        _mcp.app,
        [
            "push",
            str(tmp_path),
            "--name",
            "weather",
            "--group",
            "atlas",
            "--language",
            "python",
            "--transport",
            "stdio",
        ],
    )
    assert result.exit_code != 0
    assert "nope" in result.output


def test_push_scans_the_folder_before_uploading(tmp_path, monkeypatch):
    """A credential in the folder is refused before any request leaves the CLI."""
    (tmp_path / "config.py").write_text('TOKEN = "ghp_' + "a" * 36 + '"\n')
    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "fixture")
    )
    sent: list[httpx.Request] = []

    def request(request: httpx.Request) -> httpx.Response:
        """Record a request that should never be sent."""
        sent.append(request)
        return httpx.Response(500)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(request))
    )
    result = CliRunner().invoke(
        _mcp.app,
        [
            "push",
            str(tmp_path),
            "--name",
            "weather",
            "--group",
            "atlas",
            "--language",
            "python",
            "--transport",
            "stdio",
        ],
    )
    assert result.exit_code != 0
    assert "credentials" in result.output.lower()
    assert sent == []


def test_pull_requires_a_destination():
    """The destination has no default, as the harness pull's has none."""
    result = CliRunner().invoke(_mcp.app, ["pull", "atlas-weather"])
    assert result.exit_code == 2
    assert "DESTINATION" in result.output.upper()


def _serve(monkeypatch, handler) -> list[httpx.Request]:
    """Point the CLI's login and client at *handler*; returns the requests it saw."""
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        """Keep the request, then answer it."""
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "fixture")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(record))
    )
    return seen


def test_pull_refuses_bytes_that_differ_from_the_current_digest(tmp_path, monkeypatch):
    """A valid archive of other bytes fails the pull and leaves no destination."""
    expected = "sha256:" + hashlib.sha256(pack({"s.py": b"wanted\n"})).hexdigest()
    other = pack({"s.py": b"other\n"})
    _serve(
        monkeypatch,
        lambda request: (
            httpx.Response(200, content=other)
            if request.url.path.endswith("/archive")
            else httpx.Response(200, json={"slug": "a-b", "digest": expected})
        ),
    )
    destination = tmp_path / "download"
    result = CliRunner().invoke(_mcp.app, ["pull", "a-b", str(destination)])
    assert result.exit_code != 0, result.output
    assert not destination.exists()


def test_pull_of_a_named_digest_asks_for_it_alone(tmp_path, monkeypatch):
    """Bare uppercase hex is sent in the stored form, with no metadata read."""
    archive = pack({"s.py": b"older\n"})
    sha = hashlib.sha256(archive).hexdigest()
    seen = _serve(monkeypatch, lambda request: httpx.Response(200, content=archive))
    destination = tmp_path / "download"
    result = CliRunner().invoke(
        _mcp.app, ["pull", "a-b", str(destination), "--digest", sha.upper()]
    )
    assert result.exit_code == 0, result.output
    [request] = seen
    assert request.url.path.endswith("/mcp-catalog/a-b/archive")
    assert request.url.params["revision"] == f"sha256:{sha}"
    assert (destination / "s.py").read_bytes() == b"older\n"


def test_pull_refuses_a_malformed_digest_before_any_request(tmp_path, monkeypatch):
    """A digest that is not 64 hex characters never reaches the server."""
    seen = _serve(monkeypatch, lambda request: httpx.Response(500))
    destination = tmp_path / "download"
    result = CliRunner().invoke(
        _mcp.app, ["pull", "a-b", str(destination), "--digest", "sha256:abc"]
    )
    assert result.exit_code == 2
    assert "Not a sha256 digest" in result.output
    assert seen == [] and not destination.exists()


@pytest.mark.parametrize("refused", ["metadata", "archive"])
def test_pull_reports_the_servers_refusal(tmp_path, monkeypatch, refused):
    """A 404 from either read is reported and nothing is written."""
    digest = "sha256:" + "a" * 64
    _serve(
        monkeypatch,
        lambda request: (
            httpx.Response(404, json={"detail": "not held here"})
            if request.url.path.endswith("/archive") == (refused == "archive")
            else httpx.Response(200, json={"digest": digest})
        ),
    )
    destination = tmp_path / "download"
    result = CliRunner().invoke(_mcp.app, ["pull", "a-b", str(destination)])
    assert result.exit_code == 2
    assert "not held here" in result.output
    assert not destination.exists()
