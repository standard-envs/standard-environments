"""`se sandbox setup ssh`, `se sandbox ssh` and `ssh-connect`, on a temporary home."""

import asyncio
import fcntl
import gc
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets.asyncio.client as ws_client
from typer.testing import CliRunner
from websockets.datastructures import Headers
from websockets.exceptions import (
    ConnectionClosedError,
    ConnectionClosedOK,
    InvalidStatus,
)
from websockets.frames import Close
from websockets.http11 import Response as WsResponse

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
    monkeypatch.delenv("GE_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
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
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = _sandbox_ssh._socket_folder(ssh_dir)
    assert path == ssh_dir / "config"
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(str(sock_dir / f"{'0' * 40}.agent").encode()) <= 103
    lines = path.read_text().splitlines()
    for option in (
        "ForwardAgent no",
        "ForwardX11 no",
        "Port 22",
        "IdentityFile none",
        "IdentitiesOnly no",
        "StrictHostKeyChecking yes",
    ):
        assert f"    {option}" in lines
    assert f'    IdentityAgent "{sock_dir}/%C.agent"' in lines
    assert f'    UserKnownHostsFile "{ssh_dir}/%C.known_hosts"' in lines
    proxy = next(line for line in lines if line.startswith("    ProxyCommand "))
    assert f"'{tmp_path}/bin dir/se' sandbox ssh-connect" in proxy
    assert f"--dir {shlex.quote(str(ssh_dir))}" in proxy
    assert f"--config-home {shlex.quote(str(tmp_path / 'se config'))}" in proxy
    assert proxy.endswith("--port %p -- '%h'")


def test_write_config_tightens_a_loose_folder_and_refuses_a_symlink(
    tmp_path: Path,
) -> None:
    """The included SSH folder is made 0700 before writing, and symlinks are refused."""
    ssh_dir = _sandbox_ssh.folder()
    ssh_dir.mkdir(parents=True)
    ssh_dir.chmod(0o755)
    path = _sandbox_ssh.write_config()
    assert ssh_dir.stat().st_mode & 0o777 == 0o700
    assert path.is_file()

    path.unlink()
    ssh_dir.rmdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    ssh_dir.symlink_to(target)
    with pytest.raises(_push.PushRefused, match="unsafe SSH directory"):
        _sandbox_ssh.write_config()
    assert not (target / "config").exists()


def test_a_name_in_someone_elses_link_cannot_leave_its_quotes() -> None:
    """A git link picks host and login name, and `ssh` before 9.6 gives both to a shell
    as they are: a quote in the host skips our block, the login name is never passed."""
    text = _sandbox_ssh.write_config().read_text()
    head, block = text.split("Match ", 1)
    assert head.split() == ["Host", "*.sandbox", "User", "sandbox"]
    assert block.startswith('originalhost "!*\'*,*.sandbox" user sandbox\n')
    assert "%r" not in text


def test_no_jump_host_line_stops_older_ssh_from_reading_our_command() -> None:
    """OpenSSH up to 10.0, as released, ignores a `ProxyCommand` below any `ProxyJump`,
    even `none`, and then looks `NAME.sandbox` up in DNS."""
    assert "ProxyJump" not in _sandbox_ssh.write_config().read_text()


@pytest.mark.parametrize(
    ("target", "ours"),
    [("box.sandbox", True), ("sandbox@box.sandbox", True), ("root@box.sandbox", False)],
)
def test_ssh_takes_our_command_for_the_one_login_name(
    tmp_path: Path, target: str, ours: bool
) -> None:
    """The system `ssh` reads our block and uses no jump host set for every host."""
    ours_text = _sandbox_ssh.write_config().read_text()
    config = tmp_path / "config"
    config.write_text(f"{ours_text}\nHost *\n    ProxyJump jump.example\n")
    argv = ["ssh", "-G", "-F", str(config), target]
    found = subprocess.run(argv, capture_output=True, text=True, check=True).stdout
    assert ("sandbox ssh-connect" in found) is ours
    assert ("jump.example" in found) is not ours


def test_socket_folder_uses_ssh_dir_when_short_and_falls_back_when_long(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Normal `~/.config/se/ssh` keeps sockets inline; long folders stay <= 103 B."""
    short_dir = Path("/Users/a/.config/se/ssh")
    assert _sandbox_ssh._socket_folder(short_dir) == short_dir

    long_dir = Path("/a" * 40 + "/ssh")
    fallback = _sandbox_ssh._socket_folder(long_dir)
    assert fallback != long_dir
    assert len(str(fallback / f"{'0' * 40}.agent").encode()) <= 103
    assert str(fallback).startswith(f"/tmp/se-ssh-{os.getuid()}-")

    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/u")
    xdg_dir = _sandbox_ssh._socket_folder(long_dir)
    assert str(xdg_dir).startswith("/run/u/se-ssh-")
    assert len(str(xdg_dir / f"{'0' * 40}.agent").encode()) <= 103


def test_a_percent_in_the_folder_is_not_read_as_a_token(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Include reads `%%` as two characters up to OpenSSH 9.2, so it gets a `?`."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "100%"))
    assert CliRunner().invoke(app, ["sandbox", "setup", "ssh"]).exit_code == 0
    written = f"{tmp_path}/100%%/ssh"
    include = f'Include "{tmp_path}/100?/ssh/config"'
    assert include in (home / ".ssh" / "config").read_text()
    ours = (tmp_path / "100%" / "ssh" / "config").read_text()
    assert f'    UserKnownHostsFile "{written}/%C.known_hosts"' in ours
    assert f"--dir {written}" in ours
    assert f"--config-home {tmp_path}/100%%" in ours


@pytest.mark.parametrize(
    "name",
    ['q"x', 'two"q"x', "b\\x", 'b\\"x', "b\\'x", "end\\", "a[b]c", "100%", "it's"],
)
def test_ssh_reads_back_every_path_of_a_folder_with_an_odd_name(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The system `ssh` finds our block, reads each path whole, and other hosts work."""
    place = tmp_path / name
    monkeypatch.setenv("SE_CONFIG_HOME", str(place))
    assert CliRunner().invoke(app, ["sandbox", "setup", "ssh"]).exit_code == 0
    argv = ["ssh", "-G", "-F", str(home / ".ssh" / "config")]
    subprocess.run([*argv, "github.com"], capture_output=True, check=True)
    found = subprocess.run([*argv, "box.sandbox"], capture_output=True, text=True)
    assert f"\nuserknownhostsfile {place}/ssh/" in found.stdout
    lines = found.stdout.replace("%%", "%").splitlines()
    words = shlex.split(next(x for x in lines if x.startswith("proxycommand ")))
    assert words[words.index("--dir") + 1] == str(place / "ssh")
    assert words[words.index("--config-home") + 1] == str(place)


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


class _FakeWebSocket:
    """In-memory WebSocket stand-in recording sent frames, close calls and replies."""

    def __init__(
        self,
        incoming: list[bytes | str],
        *,
        close_exc: BaseException | None = None,
        wait_for_close: bool = False,
        close_waits_for_raise: bool = False,
    ) -> None:
        """Queue *incoming* frames and optional close error or hang-until-close."""
        self.incoming = list(incoming)
        self.close_exc = close_exc
        self.wait_for_close = wait_for_close
        self.close_waits_for_raise = close_waits_for_raise
        self.sent: list[bytes] = []
        self.closed: list[tuple[int, str]] = []
        self._closed_event = asyncio.Event()
        self._raised_event = asyncio.Event()

    async def send(self, data: bytes) -> None:
        """Record an outgoing binary frame."""
        assert isinstance(data, bytes)
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Record a close frame and unblock any waiting iterator."""
        self.closed.append((code, reason))
        self._closed_event.set()
        if self.close_waits_for_raise:
            await self._raised_event.wait()

    def __aiter__(self) -> AsyncIterator[bytes | str]:
        """Yield queued incoming frames, then close or raise."""
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[bytes | str]:
        """Deliver queued frames and terminate according to the test's close mode."""
        for frame in self.incoming:
            yield frame
        if self.wait_for_close:
            await self._closed_event.wait()
            if self.close_exc is not None:
                self._raised_event.set()
                raise self.close_exc
            return
        if self.close_exc is not None:
            raise self.close_exc


def _open_pipes(payload: bytes = b"") -> tuple[int, int, int, int]:
    """Create stdin and stdout pipes, optionally prewriting *payload* without EOF."""
    in_r, in_w = os.pipe()
    out_r, out_w = os.pipe()
    if payload:
        os.write(in_w, payload)
    return in_r, in_w, out_w, out_r


def _read_all_and_close(fd: int) -> bytes:
    """Drain *fd* until EOF and close it."""
    chunks: list[bytes] = []
    try:
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def _fake_openssh(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Stand in for `ssh-keygen`, and for `ssh-add` with an agent that answers."""
    if argv[0] == "ssh-keygen":
        key_path = Path(argv[argv.index("-f") + 1])
        key_path.write_text("PRIV")
        Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAAPUB\n")
    else:
        assert argv[0] == "ssh-add", argv
    return subprocess.CompletedProcess(argv, 0, "", "")


def _mock_connect_server(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    *,
    conn_status: int = 200,
    conn_body: dict[str, Any] | None = None,
) -> list[tuple[str, str, Any]]:
    """Sign in and mock `/sandboxes` and `/sandboxes/{id}/connections`."""
    _push.save_login(_push.Login(url="https://se.example/api/ge", key="secret-key"))
    calls: list[tuple[str, str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Serve the sandbox list and the SSH connection ticket route."""
        assert request.headers["Authorization"] == "Bearer secret-key"
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/api/ge/sandboxes":
            return httpx.Response(200, json=rows)
        if request.method == "POST" and request.url.path.endswith("/connections"):
            payload = conn_body or {
                "certificate": "ssh-ed25519-cert-v01@openssh.com CERTDATA",
                "url": f"wss://gw.example/v1/ssh/{FIRST}",
                "ticket": "one-use-ticket",
                "host_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITEST",
                "expires_at": "2026-12-24T00:01:00Z",
            }
            return httpx.Response(conn_status, json=payload)
        return httpx.Response(404, json={"detail": "Not Found"})

    transport = httpx.MockTransport(answer)
    monkeypatch.setattr(_push, "client", lambda: httpx.Client(transport=transport))
    return calls


def test_ssh_connect_prepares_known_hosts_agent_and_cleans_keys_before_ws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Host key and agent cert are ready and temp keys are gone before the WS opens."""
    api_calls = _mock_connect_server(
        monkeypatch, [{"sandbox_id": FIRST, "name": "box"}]
    )
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = Path("/tmp") / f"se-t-{os.getpid()}-a"
    events: list[str] = []
    ws_kwargs: dict[str, Any] = {}
    fake_ws = _FakeWebSocket([b"SSH-2.0-OpenSSH\r\n", b"banner"])

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        start_new_session: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Stand in for ssh-keygen, ssh-add and ssh-agent, checking lock and output."""
        cmd = argv[0]
        if cmd == "ssh-keygen":
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("PRIVATE-KEY")
            Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAAPUB test@local\n")
            events.append("keygen")
            return subprocess.CompletedProcess(argv, 0, "noisy keygen stdout\n", "")
        if cmd == "ssh-add" and argv[1] == "-l":
            events.append("agent-check")
            return subprocess.CompletedProcess(argv, 2, "", "no agent\n")
        if cmd == "ssh-agent":
            assert start_new_session is True
            sock = Path(argv[argv.index("-a") + 1])
            sock.write_text("")
            events.append("agent-start")
            return subprocess.CompletedProcess(
                argv,
                0,
                (
                    f"SSH_AUTH_SOCK={sock}; export SSH_AUTH_SOCK;\n"
                    "SSH_AGENT_PID=43210; export SSH_AGENT_PID;\n"
                ),
                "",
            )
        if cmd == "ssh-add" and argv[1] == "-t":
            assert argv[2] == "240"
            key_path = Path(argv[3])
            assert (
                Path(f"{key_path}-cert.pub")
                .read_text()
                .strip()
                .startswith("ssh-ed25519-cert-v01")
            )
            assert (Path(f"{key_path}-cert.pub").stat().st_mode & 0o777) == 0o600
            events.append("agent-add")
            return subprocess.CompletedProcess(argv, 0, "Identity added\n", "")
        raise AssertionError(argv)

    @asynccontextmanager
    async def fake_ws_connect(url: str, **kwargs: Any) -> AsyncIterator[_FakeWebSocket]:
        """Verify known_hosts, agent meta and deleted key temp dir before WS opens."""
        key = _sandbox_ssh._token_hash("box.sandbox", 22, "sandbox")
        assert (ssh_dir / f"{key}.known_hosts").read_text() == (
            "box.sandbox ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITEST\n"
        )
        meta = json.loads((ssh_dir / f"{key}.json").read_text())
        assert meta["sandbox_id"] == FIRST and meta["pid"] == 43210
        assert list(ssh_dir.glob("se-ssh-*")) == []
        events.append("ws-open")
        ws_kwargs.update(url=url, **kwargs)
        yield fake_ws

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", fake_run)
    monkeypatch.setattr(ws_client, "connect", fake_ws_connect)

    in_r, in_w, out_w, out_r = _open_pipes(b"client-hello")
    try:
        code = _sandbox_ssh.connect(
            "box.sandbox",
            ssh_dir=ssh_dir,
            socket_dir=sock_dir,
            stdin_fd=in_r,
            stdout_fd=out_w,
        )
    finally:
        os.close(in_w)
        os.close(in_r)
        os.close(out_w)
        if sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink()
            sock_dir.rmdir()

    relayed = _read_all_and_close(out_r)
    assert code == 0
    assert events == ["keygen", "agent-check", "agent-start", "agent-add", "ws-open"]
    assert relayed == b"SSH-2.0-OpenSSH\r\nbanner"
    assert capsys.readouterr().out == ""
    assert ws_kwargs["url"] == f"wss://gw.example/v1/ssh/{FIRST}"
    assert ws_kwargs["additional_headers"] == {"Authorization": "Bearer one-use-ticket"}
    assert ws_kwargs["compression"] is None
    assert ws_kwargs["ping_interval"] == 20
    assert ws_kwargs["ping_timeout"] == 300
    assert ws_kwargs["open_timeout"] == 60
    assert ws_kwargs["max_size"] is None
    assert ws_kwargs["proxy"] is True
    assert api_calls == [
        ("GET", "/api/ge/sandboxes", None),
        (
            "POST",
            f"/api/ge/sandboxes/{FIRST}/connections",
            {"public_key": "ssh-ed25519 AAAAPUB test@local"},
        ),
    ]


def test_ssh_connect_lock_covers_agent_steps_and_reuses_empty_live_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit 1 from `ssh-add -l` means an alive empty agent; never restart it."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": FIRST, "name": "box"}])
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = Path("/tmp") / f"se-t-{os.getpid()}-b"
    key = _sandbox_ssh._token_hash("box.sandbox", 22, "sandbox")
    lock_path = ssh_dir / f"{key}.lock"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    (ssh_dir / f"{key}.json").write_text(
        json.dumps(
            {
                "sandbox_id": FIRST,
                "pid": 54321,
                "socket": str(sock_dir / f"{key}.agent"),
                "url": "https://se.example/api/ge",
            }
        )
    )
    locked_during: list[str] = []

    def assert_locked(step: str) -> None:
        """Confirm another descriptor cannot take a non-blocking flock right now."""
        probe = os.open(lock_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked_during.append(step)
        finally:
            os.close(probe)

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        start_new_session: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Return exit 1 for ssh-add -l (empty live agent) and verify lock held."""
        if argv[0] == "ssh-keygen":
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("PRIV")
            Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAAPUB\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "ssh-add" and argv[1] == "-l":
            assert_locked("agent-check")
            return subprocess.CompletedProcess(
                argv, 1, "The agent has no identities.\n", ""
            )
        if argv[0] == "ssh-agent":
            raise AssertionError("live empty agent must not be restarted")
        if argv[0] == "ssh-add" and argv[1] == "-t":
            assert_locked("agent-add")
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    @asynccontextmanager
    async def fake_ws_connect(url: str, **kwargs: Any) -> AsyncIterator[_FakeWebSocket]:
        """Close immediately after the lock is released."""
        yield _FakeWebSocket([])

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", fake_run)
    monkeypatch.setattr(ws_client, "connect", fake_ws_connect)

    in_r, in_w, out_w, out_r = _open_pipes()
    try:
        code = _sandbox_ssh.connect(
            "box.sandbox",
            ssh_dir=ssh_dir,
            socket_dir=sock_dir,
            stdin_fd=in_r,
            stdout_fd=out_w,
        )
    finally:
        os.close(in_w)
        os.close(in_r)
        os.close(out_w)
        _read_all_and_close(out_r)
        if sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink()
            sock_dir.rmdir()

    assert code == 0
    assert locked_during == ["agent-check", "agent-add"]


def test_prune_stale_agents_stops_only_stale_unlocked_live_same_server_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pruning stops gone sandboxes on this server, skipping active or dead PIDs."""
    ssh_dir = tmp_path / "ssh"
    ssh_dir.mkdir()
    url = "https://se.example/api/ge"

    def write_entry(stem: str, sandbox_id: str, pid: int, entry_url: str) -> Path:
        """Create metadata, known_hosts, lock and socket stub for one agent."""
        sock = ssh_dir / f"{stem}.agent"
        sock.write_text("")
        (ssh_dir / f"{stem}.known_hosts").write_text("h ssh-ed25519 AAAA\n")
        (ssh_dir / f"{stem}.lock").write_text("")
        (ssh_dir / f"{stem}.json").write_text(
            json.dumps(
                {
                    "sandbox_id": sandbox_id,
                    "pid": pid,
                    "socket": str(sock),
                    "url": entry_url,
                }
            )
        )
        return sock

    live_sock = write_entry("live", FIRST, 1001, url)
    other_sock = write_entry("other", SECOND, 1002, "https://other.example/api/ge")
    busy_sock = write_entry("busy", SECOND, 1003, url)
    dead_sock = write_entry("dead", SECOND, 1004, url)
    stale_sock = write_entry("stale", SECOND, 1005, url)
    outside = tmp_path / "innocent.txt"
    outside.write_text("keep")
    (ssh_dir / "tampered.json").write_text(
        json.dumps(
            {"sandbox_id": SECOND, "pid": 1006, "socket": str(outside), "url": url}
        )
    )

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, int(sig))))
    monkeypatch.setattr(_sandbox_ssh, "_agent_alive", lambda sock: sock != dead_sock)

    busy_fd = os.open(ssh_dir / "busy.lock", os.O_RDWR)
    fcntl.flock(busy_fd, fcntl.LOCK_EX)
    try:
        _sandbox_ssh._prune_stale_agents(ssh_dir, ssh_dir, {FIRST}, url)
    finally:
        os.close(busy_fd)

    assert killed == [(1005, int(signal.SIGTERM))]
    assert outside.read_text() == "keep"
    assert not (ssh_dir / "tampered.json").exists()
    assert live_sock.exists() and (ssh_dir / "live.json").exists()
    assert other_sock.exists() and (ssh_dir / "other.json").exists()
    assert busy_sock.exists() and (ssh_dir / "busy.json").exists()
    assert not dead_sock.exists() and not (ssh_dir / "dead.json").exists()
    assert not stale_sock.exists() and not (ssh_dir / "stale.known_hosts").exists()
    assert (
        not (ssh_dir / "stale.json").exists() and not (ssh_dir / "stale.lock").exists()
    )


def test_relay_stream_rejects_text_frame_and_closes_on_stdin_eof() -> None:
    """Text frames fail with code 1003; stdin EOF sends a WebSocket Close."""
    text_ws = _FakeWebSocket(["not-binary"])
    in_r, in_w, out_w, out_r = _open_pipes()
    try:
        with pytest.raises(_push.PushRefused, match="non-binary"):
            asyncio.run(_sandbox_ssh._relay_stream(text_ws, in_r, out_w))
    finally:
        os.close(in_w)
        os.close(in_r)
        os.close(out_w)
    assert _read_all_and_close(out_r) == b""
    assert text_ws.closed[0][0] == 1003

    eof_ws = _FakeWebSocket([], wait_for_close=True)
    in_r, in_w, out_w, out_r = _open_pipes(b"from-ssh")
    os.close(in_w)
    try:
        code = asyncio.run(_sandbox_ssh._relay_stream(eof_ws, in_r, out_w))
    finally:
        os.close(in_r)
        os.close(out_w)
    assert code == 0
    assert _read_all_and_close(out_r) == b""
    assert eof_ws.sent == [b"from-ssh"]
    assert any(code == 1000 for code, _ in eof_ws.closed)


def test_relay_stream_closes_cleanly_on_ok_and_errors_on_abnormal_close() -> None:
    """Normal close exits 0 after flushing stdout; abnormal close raises PushRefused."""
    ok_ws = _FakeWebSocket(
        [b"tail"], close_exc=ConnectionClosedOK(Close(1000, ""), None)
    )
    in_r, in_w, out_w, out_r = _open_pipes()
    try:
        assert asyncio.run(_sandbox_ssh._relay_stream(ok_ws, in_r, out_w)) == 0
    finally:
        os.close(in_w)
        os.close(in_r)
        os.close(out_w)
    assert _read_all_and_close(out_r) == b"tail"

    err_ws = _FakeWebSocket(
        [], close_exc=ConnectionClosedError(Close(1006, "dropped"), None)
    )
    in_r, in_w, out_w, out_r = _open_pipes()
    try:
        with pytest.raises(_push.PushRefused, match="SSH relay closed"):
            asyncio.run(_sandbox_ssh._relay_stream(err_ws, in_r, out_w))
    finally:
        os.close(in_w)
        os.close(in_r)
        os.close(out_w)
    assert _read_all_and_close(out_r) == b""


@pytest.mark.parametrize(
    "close_exc",
    [
        ConnectionClosedError(None, Close(1000, "")),
        ConnectionClosedError(Close(1000, ""), None),
        ConnectionClosedOK(Close(1000, ""), Close(1000, ""), True),
    ],
    ids=["our-close-no-echo", "received-1000", "ok"],
)
def test_relay_stream_treats_clean_websocket_close_as_success(
    close_exc: BaseException, capsys: pytest.CaptureFixture[str]
) -> None:
    """A normal close, including no echoed frame, exits 0 and prints nothing."""
    in_r, in_w, out_w, out_r = _open_pipes()
    try:
        assert (
            asyncio.run(
                _sandbox_ssh._relay_stream(
                    _FakeWebSocket([], close_exc=close_exc), in_r, out_w
                )
            )
            == 0
        )
    finally:
        os.close(in_w)
        os.close(in_r)
        os.close(out_w)
    gc.collect()
    assert _read_all_and_close(out_r) == b""
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_relay_stream_treats_clean_close_after_upload_eof_as_success(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Upload's Close 1000 and download's no-echo close together exit 0 silently."""
    ws = _FakeWebSocket(
        [],
        close_exc=ConnectionClosedError(None, Close(1000, "")),
        wait_for_close=True,
        close_waits_for_raise=True,
    )
    in_r, in_w, out_w, out_r = _open_pipes(b"from-ssh")
    os.close(in_w)
    try:
        assert asyncio.run(_sandbox_ssh._relay_stream(ws, in_r, out_w)) == 0
    finally:
        os.close(in_r)
        os.close(out_w)
    gc.collect()
    assert _read_all_and_close(out_r) == b""
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert ws.sent == [b"from-ssh"]
    assert any(code == 1000 for code, _ in ws.closed)


@pytest.mark.parametrize(
    ("case", "close_exc", "exit_code", "expected_err"),
    [
        ("clean-no-echo", ConnectionClosedError(None, Close(1000, "")), 0, ""),
        (
            "clean-received-1000",
            ConnectionClosedError(Close(1000, ""), None),
            0,
            "",
        ),
        ("no-close-frames", ConnectionClosedError(None, None), 2, "SSH relay closed:"),
        (
            "server-1011",
            ConnectionClosedError(Close(1011, "boom"), None),
            2,
            "SSH relay closed:",
        ),
        (
            "server-1000-we-sent-1011",
            ConnectionClosedError(Close(1000, ""), Close(1011, "boom"), False),
            2,
            "SSH relay closed:",
        ),
    ],
)
def test_ssh_connect_cli_handles_clean_and_abnormal_ws_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    close_exc: BaseException,
    exit_code: int,
    expected_err: str,
) -> None:
    """Clean close exits 0 silently; abnormal close is a clean error, no traceback."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": FIRST, "name": "box"}])
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = Path("/tmp") / f"se-t-{os.getpid()}-{case}"

    @asynccontextmanager
    async def fake_ws_connect(url: str, **kwargs: Any) -> AsyncIterator[_FakeWebSocket]:
        """Yield a socket whose download ends with *close_exc*."""
        yield _FakeWebSocket([], close_exc=close_exc)

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", _fake_openssh)
    monkeypatch.setattr(ws_client, "connect", fake_ws_connect)
    try:
        result = CliRunner().invoke(
            app,
            [
                "sandbox",
                "ssh-connect",
                "--dir",
                str(ssh_dir),
                "--socket-dir",
                str(sock_dir),
                "box.sandbox",
            ],
        )
    finally:
        if sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink()
            sock_dir.rmdir()
    assert result.exit_code == exit_code, result.output
    assert result.stdout == ""
    if expected_err:
        assert result.stderr.startswith("error: ")
        assert expected_err in result.stderr
    else:
        assert result.stderr == ""
    assert "Traceback" not in result.stderr


def test_ssh_connect_cli_treats_clean_close_from_context_exit_as_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean close raised while leaving the connect context still exits 0."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": FIRST, "name": "box"}])
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = Path("/tmp") / f"se-t-{os.getpid()}-ctx"

    @asynccontextmanager
    async def closing_ws_connect(
        url: str, **kwargs: Any
    ) -> AsyncIterator[_FakeWebSocket]:
        """Raise the clean close during context exit after the relay returns."""
        try:
            yield _FakeWebSocket([])
        finally:
            raise ConnectionClosedError(None, Close(1000, ""))

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", _fake_openssh)
    monkeypatch.setattr(ws_client, "connect", closing_ws_connect)
    try:
        result = CliRunner().invoke(
            app,
            [
                "sandbox",
                "ssh-connect",
                "--dir",
                str(ssh_dir),
                "--socket-dir",
                str(sock_dir),
                "box.sandbox",
            ],
        )
    finally:
        if sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink()
            sock_dir.rmdir()
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert result.stderr == ""


def test_relay_stream_leaves_no_unread_error_when_ssh_stops_it() -> None:
    """The signal `ssh` ends us with cancels the relay; our own close is no crash."""
    ws = _FakeWebSocket(
        [],
        close_exc=ConnectionClosedError(None, Close(1000, "")),
        wait_for_close=True,
    )
    reported: list[dict[str, Any]] = []
    in_r, in_w, out_w, out_r = _open_pipes()

    async def stopped() -> None:
        """Cancel a relay that waits on both sides, as the signal handler does."""
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: reported.append(context))
        relay = asyncio.create_task(_sandbox_ssh._relay_stream(ws, in_r, out_w))
        await asyncio.sleep(0.01)
        relay.cancel()
        with suppress(asyncio.CancelledError):
            await relay
        del relay
        await asyncio.sleep(0.01)
        gc.collect()

    try:
        asyncio.run(stopped())
    finally:
        for fd in (in_w, in_r, out_w, out_r):
            os.close(fd)
    assert ws.closed
    assert reported == []


def test_relay_stream_stays_silent_on_input_after_it_has_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A last byte from `ssh` prints no traceback once the event loop is closed."""
    errors: list[BaseException | None] = []
    monkeypatch.setattr(
        threading, "excepthook", lambda args: errors.append(args.exc_value)
    )
    before = set(threading.enumerate())
    in_r, in_w, out_w, out_r = _open_pipes()
    try:
        assert (
            asyncio.run(_sandbox_ssh._relay_stream(_FakeWebSocket([]), in_r, out_w))
            == 0
        )
        os.write(in_w, b"late")
        for thread in set(threading.enumerate()) - before:
            thread.join(5)
    finally:
        os.close(in_w)
        os.close(in_r)
        os.close(out_w)
        os.close(out_r)
    assert errors == []


def test_ssh_connect_cli_reports_refused_handshake_on_stderr_and_deletes_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rejected ticket exits 2 with stderr only and leaves no key files behind."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": FIRST, "name": "box"}])
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = Path("/tmp") / f"se-t-{os.getpid()}-c"

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        start_new_session: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Stand in for local OpenSSH helpers."""
        if argv[0] == "ssh-keygen":
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("PRIV")
            Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAAPUB\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "ssh-add" and argv[1] == "-l":
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[0] == "ssh-add" and argv[1] in ("-D", "-t"):
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    @asynccontextmanager
    async def refused_ws(url: str, **kwargs: Any) -> AsyncIterator[_FakeWebSocket]:
        """Simulate the gateway refusing a bad or spent ticket with HTTP 403."""
        raise InvalidStatus(WsResponse(403, "Forbidden", Headers()))
        yield _FakeWebSocket([])  # pragma: no cover

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", fake_run)
    monkeypatch.setattr(ws_client, "connect", refused_ws)

    try:
        result = CliRunner().invoke(
            app,
            [
                "sandbox",
                "ssh-connect",
                "--dir",
                str(ssh_dir),
                "--socket-dir",
                str(sock_dir),
                "box.sandbox",
            ],
        )
    finally:
        if sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink()
            sock_dir.rmdir()

    assert result.exit_code == 2
    assert result.stdout == ""
    assert (
        "error: Could not reach the sandbox over SSH. Try again. (HTTP 403)"
        in result.stderr
    )
    assert list(ssh_dir.glob("se-ssh-*")) == []


def test_load_login_uses_config_home_when_env_unset_and_refuses_symlink_sock_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--config-home` works with env unset, and symlinked socket dirs are refused."""
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / _push.CONFIG_NAME).write_text(
        json.dumps({"url": "https://custom.example/api/ge", "key": "k"})
    )
    monkeypatch.delenv("SE_CONFIG_HOME", raising=False)
    login = _sandbox_ssh._load_login(custom)
    assert login == _push.Login(url="https://custom.example/api/ge", key="k")

    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(_push.PushRefused, match="unsafe SSH directory"):
        _sandbox_ssh._ensure_private_dir(link, strict=True)


def test_sandbox_ssh_imports_without_fcntl() -> None:
    """Importing the CLI works without `fcntl` so Windows startup stays intact."""
    probe = (
        "import sys; sys.modules['fcntl'] = None; sys.modules['ge_okf'] = None; "
        "import ge_cli.main, ge_cli._sandbox, ge_cli._sandbox_ssh"
    )
    res = subprocess.run(
        [sys.executable, "-I", "-c", probe], capture_output=True, text=True, check=False
    )
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize(
    ("first", "during_cleanup"),
    [
        (signal.SIGTERM, 0),
        (signal.SIGHUP, 0),
        (signal.SIGINT, 0),
        (signal.SIGHUP, signal.SIGTERM),
        (signal.SIGHUP, signal.SIGINT),
        (signal.SIGINT, signal.SIGHUP),
        (0, signal.SIGTERM),
    ],
)
def test_connect_cleans_key_dir_on_signal_during_setup(
    tmp_path: Path, first: int, during_cleanup: int
) -> None:
    """A signal in `connect()` setup, or one more while the key goes, leaves no key."""
    ssh_dir = tmp_path / "ssh"
    sock_dir = tmp_path / "sock"
    cfg_home = tmp_path / "cfg"
    cfg_home.mkdir()
    (cfg_home / _push.CONFIG_NAME).write_text(
        json.dumps({"url": "https://se.example/api/ge", "key": "k"})
    )
    child = (
        "import os, shutil, signal, subprocess, time\n"
        "from pathlib import Path\n"
        "from ge_cli import _sandbox, _sandbox_ssh\n"
        f"ssh_dir = Path({str(ssh_dir)!r})\n"
        f"sock_dir = Path({str(sock_dir)!r})\n"
        f"cfg_home = Path({str(cfg_home)!r})\n"
        # The run itself may be a background job that ignores these.
        "for name in ('SIGTERM', 'SIGINT', 'SIGHUP'):\n"
        "    signal.signal(getattr(signal, name), signal.SIG_DFL)\n"
        "_sandbox_ssh._MAX_SOCKET_BYTES = 1000\n"
        "remove = shutil.rmtree\n"
        "def signalled_remove(*args, **kwargs):\n"
        f"    os.kill(os.getpid(), {int(during_cleanup)})\n"
        "    remove(*args, **kwargs)\n"
        "shutil.rmtree = signalled_remove\n"
        "def fake_run(argv, *, env=None, start_new_session=False):\n"
        "    if argv[0] == 'ssh-keygen':\n"
        "        p = Path(argv[argv.index('-f') + 1])\n"
        "        p.write_text('PRIV')\n"
        "        Path(f'{p}.pub').write_text('ssh-ed25519 AAAAPUB\\n')\n"
        "        return subprocess.CompletedProcess(argv, 0, '', '')\n"
        "    raise AssertionError(argv)\n"
        "def fake_req(method, path, *, login=None, **kw):\n"
        "    if method == 'GET':\n"
        f"        return [{{'sandbox_id': {FIRST!r}, 'name': 'box'}}]\n"
        "    keys = list(ssh_dir.glob('se-ssh-*/id_ed25519'))\n"
        "    assert len(keys) == 1, keys\n"
        f"    if {int(first)}:\n"
        f"        os.kill(os.getpid(), {int(first)})\n"
        # Review note: reached only when the signal is lost, and the test then fails.
        "        time.sleep(2)\n"
        "    raise SystemExit(3)\n"
        "_sandbox_ssh._run_quiet = fake_run\n"
        "_sandbox.request = fake_req\n"
        "_sandbox_ssh.connect('box.sandbox', ssh_dir=ssh_dir, "
        "socket_dir=sock_dir, config_home=cfg_home)\n"
    )
    env = {**os.environ, "SE_CONFIG_HOME": str(cfg_home)}
    res = subprocess.run(
        [sys.executable, "-c", child], env=env, capture_output=True, text=True
    )
    assert res.returncode == (128 + first if first else 3), res.stderr
    assert list(ssh_dir.glob("se-ssh-*")) == []


@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGINT])
@pytest.mark.parametrize("moment", ["setup", "relay"])
def test_connect_keeps_ignoring_a_signal_its_caller_ignores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str, sig: signal.Signals
) -> None:
    """Under `nohup`, or in a script's background job, the session goes on."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": FIRST, "name": "box"}])
    monkeypatch.setattr(_sandbox_ssh, "_MAX_SOCKET_BYTES", 1000)
    parse = _sandbox_ssh._parse_connection

    def parse_connection(raw: Any) -> tuple[str, str, str, str]:
        """Send the signal while the private key is on disk."""
        if moment == "setup":
            os.kill(os.getpid(), sig)
        return parse(raw)

    class _SignalledWs(_FakeWebSocket):
        """Send the signal between two frames of output."""

        async def _iterate(self) -> AsyncIterator[bytes | str]:
            """Deliver the head, then the tail once a handler had time to run."""
            yield b"head-"
            if moment == "relay":
                os.kill(os.getpid(), sig)
                await asyncio.sleep(0.05)
            yield b"tail"

    @asynccontextmanager
    async def fake_ws(url: str, **kwargs: Any) -> AsyncIterator[_FakeWebSocket]:
        """Yield the socket that sends the signal."""
        yield _SignalledWs([])

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", _fake_openssh)
    monkeypatch.setattr(_sandbox_ssh, "_parse_connection", parse_connection)
    monkeypatch.setattr(ws_client, "connect", fake_ws)
    in_r, in_w, out_w, out_r = _open_pipes()
    before = signal.signal(sig, signal.SIG_IGN)
    try:
        code = _sandbox_ssh.connect(
            "box.sandbox",
            socket_dir=tmp_path / "sock",
            stdin_fd=in_r,
            stdout_fd=out_w,
        )
    finally:
        signal.signal(sig, before)
        os.close(in_w)
        os.close(in_r)
        os.close(out_w)
        output = _read_all_and_close(out_r)
    assert code == 0
    assert output == b"head-tail"


def test_connect_delivers_last_output_when_server_closes_during_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When `ws.send` sees Close during upload, `connect()` still flushes tail bytes."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": FIRST, "name": "box"}])
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = Path("/tmp") / f"se-t-{os.getpid()}-tail"
    key = _sandbox_ssh._token_hash("box.sandbox", 22, "sandbox")
    ssh_dir.mkdir(parents=True, exist_ok=True)
    (ssh_dir / f"{key}.json").write_text(
        json.dumps(
            {
                "sandbox_id": FIRST,
                "pid": 11111,
                "socket": str(sock_dir / f"{key}.agent"),
                "url": "https://se.example/api/ge",
            }
        )
    )

    class _ClosingUploadWs(_FakeWebSocket):
        """Fail uploads with Close while still delivering delayed final frames."""

        async def send(self, data: bytes) -> None:
            """Simulate the peer closing while the client is still uploading."""
            raise ConnectionClosedOK(Close(1000, ""), None)

        async def _iterate(self) -> AsyncIterator[bytes | str]:
            """Deliver head bytes, pause, then emit the final tail frame."""
            yield b"head-"
            await asyncio.sleep(0.05)
            yield b"final-tail"

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        start_new_session: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Stand in for local OpenSSH helpers."""
        if argv[0] == "ssh-keygen":
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("PRIV")
            Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAAPUB\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "ssh-add":
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    @asynccontextmanager
    async def fake_ws(url: str, **kwargs: Any) -> AsyncIterator[_FakeWebSocket]:
        """Yield a socket that closes during upload before emitting its tail."""
        yield _ClosingUploadWs([])

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", fake_run)
    monkeypatch.setattr(ws_client, "connect", fake_ws)
    in_r, in_w, out_w, out_r = _open_pipes(b"upload-chunk")
    try:
        code = _sandbox_ssh.connect(
            "box.sandbox",
            ssh_dir=ssh_dir,
            socket_dir=sock_dir,
            stdin_fd=in_r,
            stdout_fd=out_w,
        )
    finally:
        os.close(in_w)
        os.close(in_r)
        os.close(out_w)
        if sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink()
            sock_dir.rmdir()
    assert code == 0
    assert _read_all_and_close(out_r) == b"head-final-tail"


def test_connect_replaces_dead_socket_and_removes_stale_record_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dead agent socket and record are unlinked before starting a fresh agent."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": FIRST, "name": "box"}])
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = Path("/tmp") / f"se-t-{os.getpid()}-dead"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    sock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = _sandbox_ssh._token_hash("box.sandbox", 22, "sandbox")
    sock_path = sock_dir / f"{key}.agent"
    meta_path = ssh_dir / f"{key}.json"
    sock_path.write_text("stale-socket")
    meta_path.write_text(
        json.dumps(
            {
                "sandbox_id": FIRST,
                "pid": 999999,
                "socket": str(sock_path),
                "url": "https://se.example/api/ge",
            }
        )
    )

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        start_new_session: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Refuse to bind if the dead socket still exists, like real ssh-agent."""
        if argv[0] == "ssh-keygen":
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("PRIV")
            Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAAPUB\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "ssh-add" and argv[1] == "-l":
            return subprocess.CompletedProcess(argv, 2, "", "Could not connect")
        if argv[0] == "ssh-agent":
            target = Path(argv[argv.index("-a") + 1])
            if target.exists():
                return subprocess.CompletedProcess(
                    argv, 1, "", "bind: Address already in use"
                )
            assert not meta_path.exists()
            target.write_text("new-socket")
            return subprocess.CompletedProcess(
                argv, 0, "SSH_AGENT_PID=424242; export SSH_AGENT_PID;\n", ""
            )
        if argv[0] == "ssh-add" and argv[1] == "-t":
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    @asynccontextmanager
    async def fake_ws(url: str, **kwargs: Any) -> AsyncIterator[_FakeWebSocket]:
        """Close cleanly after agent replacement."""
        yield _FakeWebSocket([])

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", fake_run)
    monkeypatch.setattr(ws_client, "connect", fake_ws)
    in_r, in_w, out_w, out_r = _open_pipes()
    try:
        code = _sandbox_ssh.connect(
            "box.sandbox",
            ssh_dir=ssh_dir,
            socket_dir=sock_dir,
            stdin_fd=in_r,
            stdout_fd=out_w,
        )
    finally:
        os.close(in_w)
        os.close(in_r)
        os.close(out_w)
        _read_all_and_close(out_r)
        if sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink()
            sock_dir.rmdir()
    assert code == 0
    assert json.loads(meta_path.read_text())["pid"] == 424242


@pytest.mark.parametrize(
    "bad_key", ["ssh-ed25519 AAAA\nevil", "ssh-ed25519 AAAA\revil"]
)
def test_connect_refuses_host_key_with_line_break(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_key: str
) -> None:
    """A host key containing CR or LF is refused by `connect()` before writing files."""
    _mock_connect_server(
        monkeypatch,
        [{"sandbox_id": FIRST, "name": "box"}],
        conn_body={
            "certificate": "ssh-ed25519-cert-v01@openssh.com CERTDATA",
            "url": f"wss://gw.example/v1/ssh/{FIRST}",
            "ticket": "one-use-ticket",
            "host_key": bad_key,
            "expires_at": "2026-12-24T00:01:00Z",
        },
    )
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = tmp_path / "sock"
    monkeypatch.setattr(_sandbox_ssh, "_MAX_SOCKET_BYTES", 1000)

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        start_new_session: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Allow keygen only; agent steps must never be reached."""
        if argv[0] == "ssh-keygen":
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("PRIV")
            Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAAPUB\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", fake_run)
    with pytest.raises(_push.PushRefused, match="malformed host key"):
        _sandbox_ssh.connect("box.sandbox", ssh_dir=ssh_dir, socket_dir=sock_dir)
    assert list(ssh_dir.glob("*.known_hosts")) == []


def test_connect_empties_agent_on_owner_mismatch_and_prunes_unrecorded_agent_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching login/sandbox or missing `.json` runs `ssh-add -D` before adding."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": SECOND, "name": "box"}])
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = Path("/tmp") / f"se-t-{os.getpid()}-own"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    key = _sandbox_ssh._token_hash("box.sandbox", 22, "sandbox")
    sock_path = sock_dir / f"{key}.agent"
    meta_path = ssh_dir / f"{key}.json"
    meta_path.write_text(
        json.dumps(
            {
                "sandbox_id": FIRST,
                "pid": 77777,
                "socket": str(sock_path),
                "url": "https://other.example/api/ge",
            }
        )
    )
    steps: list[str] = []

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        start_new_session: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Track agent clear before key add."""
        if argv[0] == "ssh-keygen":
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("PRIV")
            Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAAPUB\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "ssh-add" and argv[1] == "-l":
            return subprocess.CompletedProcess(argv, 0, "256 SHA256:old\n", "")
        if argv[0] == "ssh-add" and argv[1] == "-D":
            steps.append("clear")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "ssh-add" and argv[1] == "-t":
            steps.append("add")
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    @asynccontextmanager
    async def fake_ws(url: str, **kwargs: Any) -> AsyncIterator[_FakeWebSocket]:
        """Close immediately."""
        yield _FakeWebSocket([])

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", fake_run)
    monkeypatch.setattr(ws_client, "connect", fake_ws)
    try:
        in_r, in_w, out_w, out_r = _open_pipes()
        try:
            assert (
                _sandbox_ssh.connect(
                    "box.sandbox",
                    ssh_dir=ssh_dir,
                    socket_dir=sock_dir,
                    stdin_fd=in_r,
                    stdout_fd=out_w,
                )
                == 0
            )
        finally:
            os.close(in_w)
            os.close(in_r)
            os.close(out_w)
            _read_all_and_close(out_r)
        assert steps == ["clear", "add"]
        assert json.loads(meta_path.read_text()) == {
            "sandbox_id": SECOND,
            "pid": 77777,
            "socket": str(sock_path),
            "url": "https://se.example/api/ge",
        }

        meta_path.unlink()
        steps.clear()
        in_r, in_w, out_w, out_r = _open_pipes()
        try:
            assert (
                _sandbox_ssh.connect(
                    "box.sandbox",
                    ssh_dir=ssh_dir,
                    socket_dir=sock_dir,
                    stdin_fd=in_r,
                    stdout_fd=out_w,
                )
                == 0
            )
        finally:
            os.close(in_w)
            os.close(in_r)
            os.close(out_w)
            _read_all_and_close(out_r)
        assert steps == ["clear", "add"]
        assert json.loads(meta_path.read_text())["pid"] is None

        sock_path.write_text("")
        killed: list[int] = []
        steps.clear()
        monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(pid))
        _sandbox_ssh._prune_stale_agents(
            ssh_dir, sock_dir, set(), "https://se.example/api/ge"
        )
        assert killed == []
        assert steps == ["clear"]
        assert not sock_path.exists() and not meta_path.exists()
    finally:
        if sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink()
            sock_dir.rmdir()


def test_connect_sweeps_old_key_dirs_and_reports_socks_proxy_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old user-owned `se-ssh-*` dirs are swept; SOCKS errors print one clean line."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": FIRST, "name": "box"}])
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = Path("/tmp") / f"se-t-{os.getpid()}-socks"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    old_dir = ssh_dir / "se-ssh-old"
    old_dir.mkdir()
    (old_dir / "id_ed25519").write_text("OLD")
    old_time = time.time() - 7200
    os.utime(old_dir, (old_time, old_time))
    young_dir = ssh_dir / "se-ssh-young"
    young_dir.mkdir()
    (young_dir / "id_ed25519").write_text("NEW")
    target = tmp_path / "keep-target"
    target.mkdir()
    link_dir = ssh_dir / "se-ssh-link"
    link_dir.symlink_to(target)

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        start_new_session: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Stand in for local OpenSSH helpers."""
        if argv[0] == "ssh-keygen":
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("PRIV")
            Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAAPUB\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "ssh-add":
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    @asynccontextmanager
    async def socks_ws(url: str, **kwargs: Any) -> AsyncIterator[_FakeWebSocket]:
        """Simulate `websockets` lacking `python-socks` under a SOCKS proxy."""
        raise ImportError("python-socks is required to use a SOCKS proxy")
        yield _FakeWebSocket([])  # pragma: no cover

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", fake_run)
    monkeypatch.setattr(ws_client, "connect", socks_ws)
    try:
        result = CliRunner().invoke(
            app,
            [
                "sandbox",
                "ssh-connect",
                "--dir",
                str(ssh_dir),
                "--socket-dir",
                str(sock_dir),
                "box.sandbox",
            ],
        )
    finally:
        if sock_dir.exists():
            for child in sock_dir.iterdir():
                child.unlink()
            sock_dir.rmdir()
    assert result.exit_code == 2
    assert "error: SOCKS proxies are not supported for sandbox SSH." in result.stderr
    assert "Traceback" not in result.stderr
    assert not old_dir.exists()
    assert young_dir.exists()
    assert link_dir.is_symlink() and target.exists()


def test_connect_checks_the_shared_socket_dir_before_it_stops_an_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent in an unsafe folder is not ours, so its recorded number stays alone."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": FIRST, "name": "box"}])
    ssh_dir = tmp_path / "ssh"
    ssh_dir.mkdir()
    sock_dir = tmp_path / "sock"
    sock_dir.mkdir()
    sock_dir.chmod(0o755)
    record = ssh_dir / "gone.json"
    record.write_text(
        json.dumps(
            {
                "sandbox_id": SECOND,
                "pid": 4242,
                "socket": str(sock_dir / "gone.agent"),
                "url": "https://se.example/api/ge",
            }
        )
    )
    killed: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", _fake_openssh)
    monkeypatch.setattr(_sandbox_ssh, "_MAX_SOCKET_BYTES", 1000)
    with pytest.raises(_push.PushRefused, match="unsafe permissions"):
        _sandbox_ssh.connect("box.sandbox", ssh_dir=ssh_dir, socket_dir=sock_dir)
    assert killed == []


def test_connect_refuses_shared_socket_dir_with_wrong_owner_or_open_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared `/tmp` socket dir owned by someone else or open to others is refused."""
    _mock_connect_server(monkeypatch, [{"sandbox_id": FIRST, "name": "box"}])
    ssh_dir = tmp_path / "se config" / "ssh"
    sock_dir = Path("/tmp") / f"se-t-{os.getpid()}-perm"
    sock_dir.mkdir(exist_ok=True)
    os.chmod(sock_dir, 0o755)

    def fake_run(
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        start_new_session: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Allow keygen only; agent steps must never run on an unsafe socket dir."""
        if argv[0] == "ssh-keygen":
            key_path = Path(argv[argv.index("-f") + 1])
            key_path.write_text("PRIV")
            Path(f"{key_path}.pub").write_text("ssh-ed25519 AAAAPUB\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    monkeypatch.setattr(_sandbox_ssh, "_run_quiet", fake_run)
    try:
        with pytest.raises(_push.PushRefused, match="unsafe permissions"):
            _sandbox_ssh.connect("box.sandbox", ssh_dir=ssh_dir, socket_dir=sock_dir)
        assert list(ssh_dir.glob("*.known_hosts")) == []

        os.chmod(sock_dir, 0o700)
        sock_ino = sock_dir.stat().st_ino
        real_fstat = os.fstat

        def foreign_fstat(fd: int) -> os.stat_result:
            """Report another user's uid when `connect()` checks *sock_dir*."""
            info = real_fstat(fd)
            if info.st_ino == sock_ino:
                return os.stat_result(
                    (
                        info.st_mode,
                        info.st_ino,
                        info.st_dev,
                        info.st_nlink,
                        os.getuid() + 1,
                        info.st_gid,
                        info.st_size,
                        info.st_atime,
                        info.st_mtime,
                        info.st_ctime,
                    )
                )
            return info

        monkeypatch.setattr(os, "fstat", foreign_fstat)
        with pytest.raises(_push.PushRefused, match="unsafe SSH directory"):
            _sandbox_ssh.connect("box.sandbox", ssh_dir=ssh_dir, socket_dir=sock_dir)
        assert list(ssh_dir.glob("*.known_hosts")) == []
    finally:
        if sock_dir.exists():
            sock_dir.rmdir()
