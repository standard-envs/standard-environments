"""`se sandbox setup ssh` and `se sandbox ssh`, on a temporary home and without ssh."""

import os
import subprocess
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push, _sandbox_ssh, _workflow_state
from ge_cli.main import app

FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Give every test its own home and `se` folder, so none touches the real ~/.ssh."""
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "se config"))
    program = tmp_path / "bin dir" / "se"
    program.parent.mkdir()
    program.touch(mode=0o755)
    monkeypatch.setattr("sys.argv", [str(program)])
    assert Path.home() == folder
    return folder


def _block(tmp_path: Path, end: bytes = b"\n") -> bytes:
    """The two lines `setup ssh` adds, ending the way the file's lines end."""
    include = f'Include "{tmp_path}/se config/ssh/config"'.encode()
    return b"# Added by `se sandbox setup ssh`" + end + include + end


@pytest.mark.parametrize(
    ("before", "end"),
    [
        (b"Host *\n  ForwardAgent yes", b"\n"),
        (b"# mine\r\nHost x\r\n  User me\r\n", b"\r\n"),
        (b"", b"\n"),
        (None, b"\n"),
    ],
    ids=["no-last-newline", "crlf", "empty", "missing"],
)
def test_setup_ssh_puts_one_include_on_top_and_keeps_every_other_byte(
    tmp_path: Path, home: Path, before: bytes | None, end: bytes
) -> None:
    """A second run changes nothing; a linked file stays linked and keeps its mode."""
    config = home / ".ssh" / "config"
    if before is not None:
        config.parent.mkdir()
        (tmp_path / "linked").write_bytes(before)
        (tmp_path / "linked").chmod(0o640)
        config.symlink_to(tmp_path / "linked")
    for _run in range(2):
        result = CliRunner().invoke(app, ["sandbox", "setup", "ssh"])
        assert result.exit_code == 0, result.output
        assert config.read_bytes() == _block(tmp_path, end) + (before or b"")
    assert config.is_symlink() is (before is not None)
    assert config.stat().st_mode & 0o777 == (0o600 if before is None else 0o640)


def test_a_rerun_puts_the_include_back_above_a_line_added_over_it(
    tmp_path: Path, home: Path
) -> None:
    """A global option above the Include would win over ours, so ours moves back up."""
    config = home / ".ssh" / "config"
    assert CliRunner().invoke(app, ["sandbox", "setup", "ssh"]).exit_code == 0
    assert config.parent.stat().st_mode & 0o777 == 0o700
    config.write_bytes(b"ForwardAgent yes\n" + config.read_bytes() + b"Host x\n")
    assert CliRunner().invoke(app, ["sandbox", "setup", "ssh"]).exit_code == 0
    assert config.read_bytes() == _block(tmp_path) + b"ForwardAgent yes\nHost x\n"


def test_a_later_crlf_line_adds_no_second_include(tmp_path: Path, home: Path) -> None:
    """The line endings lower down do not change how our own lines are recognized."""
    config = home / ".ssh" / "config"
    assert CliRunner().invoke(app, ["sandbox", "setup", "ssh"]).exit_code == 0
    config.write_bytes(config.read_bytes() + b"Host x\r\n")
    assert CliRunner().invoke(app, ["sandbox", "setup", "ssh"]).exit_code == 0
    assert config.read_bytes() == _block(tmp_path) + b"Host x\r\n"


@pytest.mark.parametrize("shape", ["folder", "loop", "file-for-folder"])
def test_a_config_that_cannot_be_written_is_named_and_left(
    home: Path, shape: str
) -> None:
    """No traceback, and whatever the person has there stays as it was."""
    config = home / ".ssh" / "config"
    if shape == "file-for-folder":
        config.parent.write_bytes(b"not a folder")
    else:
        config.parent.mkdir()
        if shape == "folder":
            config.mkdir()
        else:
            config.symlink_to(config)
    result = CliRunner().invoke(app, ["sandbox", "setup", "ssh"])
    assert result.exit_code == 2, result.output
    assert f"error: cannot write {config}" in result.output
    if shape == "file-for-folder":
        assert config.parent.read_bytes() == b"not a folder"
    else:
        assert config.is_dir() if shape == "folder" else config.is_symlink()


def test_our_config_is_private_and_keeps_the_persons_agent_out(tmp_path: Path) -> None:
    """A group-writable included file stops every ssh, whatever the umask is."""
    before = os.umask(0o002)
    try:
        path = _sandbox_ssh.write_config()
    finally:
        os.umask(before)
    assert path == tmp_path / "se config" / "ssh" / "config"
    assert path.stat().st_mode & 0o777 == 0o600
    lines = path.read_text().splitlines()
    for option in ("ForwardAgent no", "ForwardX11 no", "Port 22", "IdentityFile none"):
        assert f"    {option}" in lines
    assert f"    ProxyCommand '{tmp_path}/bin dir/se' sandbox ssh-connect %h" in lines
    assert f'    IdentityAgent "{tmp_path}/se config/ssh/%h.agent"' in lines


def test_a_percent_in_the_folder_is_not_read_as_a_token(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ssh` expands `%` in the Include too, where a bad token stops every host."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "100%"))
    assert CliRunner().invoke(app, ["sandbox", "setup", "ssh"]).exit_code == 0
    written = f"{tmp_path}/100%%/ssh"
    assert f'Include "{written}/config"' in (home / ".ssh" / "config").read_text()
    ours = (tmp_path / "100%" / "ssh" / "config").read_text()
    assert f'    IdentityAgent "{written}/%h.agent"' in ours
    assert f'    UserKnownHostsFile "{written}/%h.known_hosts"' in ours


def _server(
    monkeypatch: pytest.MonkeyPatch, status: int, body: object
) -> list[list[str]]:
    """Sign in to a fake server, and record what would have been run as `ssh`."""
    _push.save_login(_push.Login(url="https://se.example/api/ge", key="key"))

    def answer(request: httpx.Request) -> httpx.Response:
        """Serve the list only to the key, on the list route."""
        assert request.url.path == "/api/ge/sandboxes"
        assert request.headers["Authorization"] == "Bearer key"
        return httpx.Response(status, json=body)

    transport = httpx.MockTransport(answer)
    monkeypatch.setattr(_push, "client", lambda: httpx.Client(transport=transport))
    ran: list[list[str]] = []

    def run(argv: list[str]) -> subprocess.CompletedProcess[bytes]:
        """Stand in for ssh, ending with a status of its own."""
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 3)

    monkeypatch.setattr(_sandbox_ssh.subprocess, "run", run)
    return ran


@pytest.mark.parametrize("typed", ["Box", "box.sandbox", FIRST])
def test_ssh_runs_the_system_ssh_on_the_id_with_our_config_alone(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, typed: str
) -> None:
    """The command's flags reach the sandbox, and ssh's status is ours."""
    rows = [{"sandbox_id": FIRST, "name": "box"}, {"sandbox_id": SECOND, "name": "b"}]
    ran = _server(monkeypatch, 200, rows)
    result = CliRunner().invoke(app, ["sandbox", "ssh", typed, "--", "ls", "-la"])
    assert result.exit_code == 3, result.output
    config = str(tmp_path / "se config" / "ssh" / "config")
    assert ran == [["ssh", "-F", config, f"{FIRST}.sandbox", "--", "ls", "-la"]]
    assert not (home / ".ssh").exists()


@pytest.mark.parametrize(
    ("status", "body", "said"),
    [
        (404, {"detail": "Not Found"}, "This server does not run sandboxes."),
        (403, {"detail": "only the owner may access this resource"}, "only the owner"),
        (200, [], "no sandbox named box"),
        (
            200,
            [{"sandbox_id": i, "name": "box"} for i in (FIRST, SECOND)],
            f"use an id: {FIRST} {SECOND}",
        ),
    ],
    ids=["no-sandboxes", "refused", "none", "two-of-one-name"],
)
def test_ssh_runs_nothing_unless_one_sandbox_is_named(
    monkeypatch: pytest.MonkeyPatch, status: int, body: object, said: str
) -> None:
    """The person reads why, and no shell opens on a guess."""
    ran = _server(monkeypatch, status, body)
    result = CliRunner().invoke(app, ["sandbox", "ssh", "box"])
    assert result.exit_code == 2
    assert "error: " in result.output and said in result.output
    assert ran == []


@pytest.mark.parametrize("content", ["a\r\nb\n", b"a\r\nb\n"], ids=["text", "bytes"])
def test_replace_file_writes_the_same_bytes_for_text_and_bytes(
    tmp_path: Path, content: str | bytes
) -> None:
    """Its text callers write what they did before it also took bytes."""
    _workflow_state.replace_file(tmp_path / "new" / "file", content, mode=0o640)
    assert (tmp_path / "new" / "file").read_bytes() == b"a\r\nb\n"
    assert (tmp_path / "new" / "file").stat().st_mode & 0o777 == 0o640
    assert list((tmp_path / "new").iterdir()) == [tmp_path / "new" / "file"]
