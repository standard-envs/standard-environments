"""Harness CLI packaging preserves local source and immutable download identity."""

import httpx
from typer.testing import CliRunner

from ge_cli import _harness, _push
from ge_core.harness_package import unpack


def test_init_preserves_existing_project_and_requires_implementation(tmp_path):
    """A starter is explicit and existing project metadata survives initialization."""
    (tmp_path / "ge.toml").write_text('schema = 1\n[other]\nvalue = "keep"\n')
    runner = CliRunner()
    result = runner.invoke(_harness.app, ["init", str(tmp_path), "--name", "native"])
    assert result.exit_code == 0, result.output
    assert 'value = "keep"' in (tmp_path / "ge.toml").read_text()
    assert "NotImplementedError" in (tmp_path / "ge_harness.py").read_text()
    validation = runner.invoke(_harness.app, ["validate", str(tmp_path)])
    assert validation.exit_code == 0, validation.output
    assert "runtime validation still required" in validation.output
    assert runner.invoke(_harness.app, ["init", str(tmp_path)]).exit_code != 0


def test_push_and_pull_preserve_executable_source(tmp_path, monkeypatch):
    """The CLI uses the archive endpoint and restores executable files on pull."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "ge.toml").write_text('[harness]\nname="native"\n')
    script = project / "run.sh"
    script.write_text("#!/bin/sh\necho hello\n")
    script.chmod(0o755)
    (project / ".env").write_text("SECRET=local-only")
    version = "00000000-0000-4000-8000-000000000001"
    captured = []

    def request(request):
        """Persist the uploaded bytes and serve them to the pull command."""
        assert request.headers["authorization"] == "Bearer fixture"
        if request.method == "POST":
            captured.append(request.content)
            return httpx.Response(
                201,
                json={
                    "name": "native",
                    "version_id": version,
                    "digest": "sha256:" + "a" * 64,
                },
            )
        return httpx.Response(200, content=captured[0])

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "fixture")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(request))
    )
    runner = CliRunner()
    pushed = runner.invoke(_harness.app, ["push", str(project)])
    assert pushed.exit_code == 0, pushed.output
    assert f"/harnesses/versions/{version}" in pushed.output
    assert ".env" not in unpack(captured[0])
    destination = tmp_path / "download"
    pulled = runner.invoke(_harness.app, ["pull", version, str(destination)])
    assert pulled.exit_code == 0, pulled.output
    assert (destination / "run.sh").read_bytes() == script.read_bytes()
    assert (destination / "run.sh").stat().st_mode & 0o111


def test_pull_installed_harbor_source(tmp_path, monkeypatch):
    """Native implementations download the exact installed archive without Git."""
    from ge_core.harness_package import SourceFiles, pack

    files = SourceFiles()
    files["agents/terminus_2.py"] = b"class Terminus: pass\n"
    revision = "sha256:" + "a" * 64

    def request(request):
        """Serve the catalog identity and require it on the archive request."""
        if request.url.path.endswith("/tree"):
            return httpx.Response(
                200,
                json={
                    "repository": "Installed Harbor source",
                    "revision": revision,
                    "paths": list(files),
                    "entrypoints": list(files),
                },
            )
        assert request.url.path.endswith("/terminus-2/archive")
        assert request.url.params["revision"] == revision
        assert request.url.params["view"] == "original"
        return httpx.Response(200, content=pack(files))

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "fixture")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(request))
    )
    destination = tmp_path / "native"
    result = CliRunner().invoke(_harness.app, ["pull", "terminus-2", str(destination)])
    assert result.exit_code == 0, result.output
    assert (destination / "agents/terminus_2.py").read_bytes() == files[
        "agents/terminus_2.py"
    ]
