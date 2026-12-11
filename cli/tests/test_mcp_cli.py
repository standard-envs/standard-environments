"""The MCP CLI uses the admin gzip route and restores the catalogue archive."""

from __future__ import annotations

import httpx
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
        """Serve the admin push and the archive pull."""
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
        assert request.url.path.endswith("/mcp-catalog/atlas-weather/archive")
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
