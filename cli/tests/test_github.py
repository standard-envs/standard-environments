"""Exercise GitHub delegation with mock responses and a Docker stand-in."""

import csv
import json
import os
import signal
import subprocess
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli.main import app

runner = CliRunner()
DOCKER = ["github", "docker", "--repo", "Org/Lib", "--secret", "GITHUB"]
COMMAND = ["--", "image", "git", "log", "--oneline"]
CREATE = [
    "github",
    "pr",
    "create",
    "--repo",
    "Org/Lib",
    "--title",
    "Fix",
    "--head",
    "feature/x",
    "--base",
    "main",
]
SITE = "https://site.example"
GRANTS = "/api/ge/github-grants"
PULLS = "/api/github-git/org/lib/pulls"
URL = "https://github.com/org/lib/pull/7"
ID = "4f836ef8-f701-41be-81bc-0fd787240a40"
SOURCE = "9b2c1f6e-3a4d-4e5f-8a7b-1c2d3e4f5a6b"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[httpx.Request]:
    """Record calls across client lifetimes without opening a network connection."""
    requests: list[httpx.Request] = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SE_GITHUB_GRANT_FILE", raising=False)
    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login(SITE + "/api/ge", "host-key")
    )

    def respond(request: httpx.Request) -> httpx.Response:
        """Return the grant once and expect different authentication on the relay."""
        requests.append(request)
        assert request.url.host == "site.example"
        if request.url.path == PULLS:
            assert request.headers["Authorization"] == "Bearer delegated"
            if json.loads(request.content)["title"] == "Rejected":
                return httpx.Response(422, text="delegated host-key")
            return httpx.Response(
                201, json={"number": 7, "url": URL, "head": "feature/x", "base": "main"}
            )
        assert request.headers["Authorization"] == "Bearer host-key"
        if request.method == "DELETE":
            assert request.url.path == f"{GRANTS}/{ID}"
            return httpx.Response(204)
        assert request.url.path == GRANTS and request.method == "POST"
        return httpx.Response(
            201,
            json={
                "token": "delegated",
                "grant_id": ID,
                "expires_at": "2026-12-28T12:00:00+00:00",
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(respond))
    )
    return requests


@pytest.mark.parametrize(
    ("flags", "scope", "code"), [([], "read", 0), (["--push"], "write", 17)]
)
def test_docker(
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    scope: str,
    code: int,
    tmp_path: Path,
) -> None:
    """Check the mount while Docker is running and teardown after both exit codes."""
    if flags:
        folder = tmp_path / "scratch,space"
        folder.mkdir()
        monkeypatch.setenv("HOME", str(folder))
    mounts: list[Path] = []
    popen = subprocess.Popen

    def launch(args: list[str], **kwargs: object) -> Mock:
        """Inspect the subprocess boundary before returning a synthetic child."""
        assert args[:3] == ["docker", "run", "--rm"]
        assert args[-5:] == COMMAND
        assert "host-key" not in repr((args, kwargs))
        assert "delegated" not in repr((args, kwargs))
        mount = args[args.index("--mount") + 1]
        fields = next(csv.reader([mount]))
        assert fields[0] == "type=bind" and fields[1].startswith("src=")
        assert fields[2:] == ["dst=/run/se-github", "readonly"]
        directory = Path(fields[1].removeprefix("src="))
        mounts.append(directory)
        assert (
            directory.parent == Path.home() / ".cache" / "general-environments" / "tmp"
        )
        assert directory.stat().st_mode & 0o777 == 0o700
        token = directory / "grant"
        assert token.stat().st_mode & 0o777 == 0o600
        assert token.read_text().strip() == "delegated"
        assert os.access(directory / "helper", os.X_OK)
        assert "SE_GITHUB_GRANT_FILE=/run/se-github/grant" in args
        env = dict(
            arg.replace("/run/se-github", str(directory)).split("=", 1)
            for index, arg in enumerate(args)
            if args[index - 1] == "--env"
        )
        remote = SITE + "/api/github-git/org/lib.git"
        with monkeypatch.context() as real:
            real.setattr(subprocess, "Popen", popen)
            for url in ("https://github.com/Org/Lib.git", "git@github.com:org/lib"):
                rewritten = subprocess.check_output(
                    ["git", "ls-remote", "--get-url", url], env=env, text=True
                )
                assert rewritten.strip() == remote
            sibling = subprocess.check_output(
                ["git", "ls-remote", "--get-url", "https://github.com/Org/Library.git"],
                env=env,
                text=True,
            ).strip()
            assert sibling == remote + "rary.git"
            for url in (
                remote,
                sibling,
                remote + "2",
                remote.replace("site.", "other."),
            ):
                _, _, host, path = url.split("/", 3)
                reply = subprocess.check_output(
                    [str(directory / "helper"), "get"],
                    env=env,
                    text=True,
                    input=f"protocol=https\nhost={host}\npath={path}\n\n",
                )
                expected = (
                    "username=x-access-token\npassword=delegated\n"
                    if url == remote
                    else ""
                )
                assert reply == expected
        return Mock(wait=Mock(return_value=code))

    monkeypatch.setattr(subprocess, "Popen", launch)
    result = runner.invoke(app, [*DOCKER, *flags, *COMMAND])
    assert result.exit_code == code, (result.output, result.exception)
    assert len(mounts) == 1 and not mounts[0].exists()
    assert [r.method for r in calls] == ["POST", "DELETE"]
    assert json.loads(calls[0].content) == {
        "repo": "Org/Lib",
        "secret": "GITHUB",
        "scope": scope,
    }


def test_pr_host(calls: list[httpx.Request]) -> None:
    """Use a temporary write grant and pass all typed PR fields."""
    result = runner.invoke(app, [*CREATE, "--draft", "--body", "Details"])
    assert result.exit_code == 0 and result.stdout.strip() == URL
    assert [r.url.path for r in calls] == [GRANTS, PULLS, f"{GRANTS}/{ID}"]
    assert json.loads(calls[0].content) == {
        "repo": "Org/Lib",
        "secret": "GITHUB",
        "scope": "write",
    }
    assert json.loads(calls[1].content) == {
        "title": "Fix",
        "body": "Details",
        "head": "feature/x",
        "base": "main",
        "draft": True,
    }


def test_pr_mounted(
    calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Use the mount without reading a login or revoking the container's grant."""
    grant = tmp_path / "grant"
    grant.write_text("delegated")
    monkeypatch.setenv("SE_GITHUB_GRANT_FILE", str(grant))
    monkeypatch.setenv("SE_GITHUB_SITE", SITE)
    monkeypatch.setattr(_push, "load_login", Mock(side_effect=AssertionError))
    result = runner.invoke(app, CREATE)
    assert result.exit_code == 0 and result.stdout.strip() == URL
    assert [r.url.path for r in calls] == [PULLS]


def test_rejected(calls: list[httpx.Request]) -> None:
    """Report a PR refusal without echoing the response or leaking the grant."""
    result = runner.invoke(app, [*CREATE[:6], "Rejected", *CREATE[7:]])
    assert result.exit_code != 0 and "422" in result.output
    assert "delegated" not in result.output and "host-key" not in result.output
    assert [r.method for r in calls] == ["POST", "POST", "DELETE"]


@pytest.mark.parametrize("failure", ["missing", "signal"])
def test_interrupted(
    calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A missing Docker executable and a termination signal both unwind the grant."""
    child = Mock()

    def terminate_once() -> int:
        """Terminate during the first wait and allow the second to reap the child."""
        if child.wait.call_count == 1:
            signal.raise_signal(signal.SIGTERM)
        return -signal.SIGTERM

    child.wait.side_effect = terminate_once
    launch = Mock(return_value=child)
    if failure == "missing":
        launch.side_effect = FileNotFoundError(2, "No such file or directory", "docker")
    monkeypatch.setattr(subprocess, "Popen", launch)
    result = runner.invoke(app, [*DOCKER, *COMMAND])
    assert result.exit_code == (1 if failure == "missing" else 143)
    if failure == "signal":
        child.send_signal.assert_called_once_with(signal.SIGTERM)
        assert child.wait.call_count == 2
    else:
        assert "docker" in result.stderr.lower()
    args = launch.call_args.args[0]
    assert not Path(next(csv.reader([args[args.index("--mount") + 1]]))[1][4:]).exists()
    assert [r.method for r in calls] == ["POST", "DELETE"]


def test_docker_option(
    calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An option in the image position must not become a Docker flag."""
    launch = Mock()
    monkeypatch.setattr(subprocess, "Popen", launch)
    result = runner.invoke(app, [*DOCKER, "--", "--env", "SOME_KEY", "image"])
    assert result.exit_code == 2 and "IMAGE COMMAND" in result.output
    launch.assert_not_called()
    assert not calls


def test_revoke_failure(
    calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed deletion after PR creation must be visible without leaking details."""
    monkeypatch.setattr(
        httpx.Client, "delete", Mock(side_effect=httpx.ConnectError("host-key"))
    )
    result = runner.invoke(app, CREATE)
    assert result.exit_code == 1 and URL in result.stdout
    assert "Revocation failed" in result.stderr and "host-key" not in result.output
    assert [r.url.path for r in calls] == [GRANTS, PULLS]


def test_interrupted_issuance(
    calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A termination during grant decoding must revoke before exiting."""
    decode = httpx.Response.json

    def terminate(response: httpx.Response) -> object:
        """Simulate termination once the issue response has arrived."""
        signal.raise_signal(signal.SIGTERM)
        return decode(response)

    launch = Mock()
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(httpx.Response, "json", terminate)
    result = runner.invoke(app, [*DOCKER, *COMMAND])
    assert result.exit_code == 143
    launch.assert_not_called()
    assert [r.method for r in calls] == ["POST", "DELETE"]


def test_interrupted_launch(
    calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal during launch reaches the child before revocation and reaping."""
    child = Mock()

    def launch(*args: object) -> Mock:
        """Deliver TERM before returning the new child."""
        assert signal.SIGTERM not in signal.pthread_sigmask(signal.SIG_BLOCK, [])
        signal.raise_signal(signal.SIGTERM)
        return child

    def reap() -> int:
        """Check that the grant has already been revoked."""
        assert [r.method for r in calls] == ["POST", "DELETE"]
        return -signal.SIGTERM

    child.wait.side_effect = reap
    monkeypatch.setattr(subprocess, "Popen", launch)
    result = runner.invoke(app, [*DOCKER, *COMMAND])
    assert result.exit_code == 143
    child.send_signal.assert_called_once_with(signal.SIGTERM)
    child.wait.assert_called_once_with()


@pytest.mark.parametrize(("flags", "scope"), [([], "read"), (["--push"], "write")])
def test_docker_source(
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    scope: str,
) -> None:
    """Use a connected repository source instead of a saved secret."""
    monkeypatch.setattr(
        subprocess, "Popen", lambda *a, **k: Mock(wait=Mock(return_value=0))
    )
    result = runner.invoke(
        app,
        [
            "github",
            "docker",
            "--repo",
            "Org/Lib",
            "--source",
            SOURCE,
            *flags,
            *COMMAND,
        ],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert [r.method for r in calls] == ["POST", "DELETE"]
    assert json.loads(calls[0].content) == {
        "repo": "Org/Lib",
        "source_id": SOURCE,
        "scope": scope,
    }


def test_pr_source(calls: list[httpx.Request]) -> None:
    """Open a pull request with a connected repository's write grant."""
    result = runner.invoke(app, [*CREATE, "--source", SOURCE])
    assert result.exit_code == 0 and result.stdout.strip() == URL
    assert [r.url.path for r in calls] == [GRANTS, PULLS, f"{GRANTS}/{ID}"]
    assert json.loads(calls[0].content) == {
        "repo": "Org/Lib",
        "source_id": SOURCE,
        "scope": "write",
    }


@pytest.mark.parametrize(
    "args",
    [
        [
            "github",
            "docker",
            "--repo",
            "Org/Lib",
            "--source",
            SOURCE,
            "--secret",
            "GITHUB",
            *COMMAND,
        ],
        [*CREATE, "--source", SOURCE, "--secret", "GITHUB"],
    ],
)
def test_source_with_explicit_secret_refused(
    calls: list[httpx.Request], args: list[str]
) -> None:
    """A connected repository source cannot be combined with a saved key."""
    result = runner.invoke(app, args)
    assert result.exit_code == 2 and "not both" in result.output
    assert calls == []


@pytest.mark.parametrize(
    "args",
    [
        ["github", "docker", "--repo", "Org/Lib", "--source", "not-a-uuid", *COMMAND],
        [*CREATE, "--source", "not-a-uuid"],
    ],
)
def test_invalid_source_uuid_refused(
    calls: list[httpx.Request], args: list[str]
) -> None:
    """A malformed repository connection id stops before any request."""
    result = runner.invoke(app, args)
    assert result.exit_code == 2 and "--source" in result.output
    assert calls == []


def test_docker_needs_secret_or_source(calls: list[httpx.Request]) -> None:
    """Docker requires exactly one of the two saved-key choices."""
    result = runner.invoke(app, ["github", "docker", "--repo", "Org/Lib", *COMMAND])
    assert result.exit_code == 2 and "--secret" in result.output
    assert calls == []


def test_pr_mounted_ignores_source(
    calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A mounted container grant keeps precedence when --source is also given."""
    grant = tmp_path / "grant"
    grant.write_text("delegated")
    monkeypatch.setenv("SE_GITHUB_GRANT_FILE", str(grant))
    monkeypatch.setenv("SE_GITHUB_SITE", SITE)
    monkeypatch.setattr(_push, "load_login", Mock(side_effect=AssertionError))
    result = runner.invoke(app, [*CREATE, "--source", SOURCE])
    assert result.exit_code == 0 and result.stdout.strip() == URL
    assert [r.url.path for r in calls] == [PULLS]
