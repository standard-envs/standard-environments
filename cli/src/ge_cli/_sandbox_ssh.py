"""The SSH settings for `*.sandbox` hosts, and running the system `ssh` with them."""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from ge_cli import COMMAND, _push, _workflow_state

#: The comment above the Include that `setup ssh` adds to ~/.ssh/config.
_MARK = f"# Added by `{COMMAND} sandbox setup ssh`"

# Review findings shown invalid: the change stacked on this one adds `ssh-connect`,
# which writes the host key for `%h` as given, a name or an id, before it is read.

#: `ssh` takes the first value it reads, so these win over the person's own. `Port 22`
#: keeps their `Port` off these hosts, so the host key is looked up by name alone.
_CONFIG = """\
Host *.sandbox
    User sandbox
    Port 22
    ProxyCommand {program} sandbox ssh-connect %h
    IdentityAgent "{folder}/%h.agent"
    IdentityFile none
    IdentitiesOnly no
    UserKnownHostsFile "{folder}/%h.known_hosts"
    GlobalKnownHostsFile /dev/null
    StrictHostKeyChecking yes
    ForwardAgent no
    ForwardX11 no
"""


def folder() -> Path:
    """Where our SSH config, host keys and agent sockets live, as an absolute path."""
    return _push.config_path().parent.absolute() / "ssh"


def _literal(path: object) -> str:
    """*path* as `ssh` reads it back: a `%` there would otherwise start a token."""
    return str(path).replace("%", "%%")


def write_config() -> Path:
    """Write our config, readable by the owner only, and return it. Not handled in its
    path: a `"` stops every `ssh`, and `${` every `ssh` to a sandbox."""
    program = shutil.which(sys.argv[0]) or shutil.which(COMMAND)
    if program is None:
        raise _push.PushRefused(f"cannot find the `{COMMAND}` program on PATH")
    path = folder() / "config"
    # The full path, as a desktop app starts with a short PATH; links are kept.
    quoted = shlex.quote(str(Path(program).absolute()))
    text = _CONFIG.format(program=_literal(quoted), folder=_literal(path.parent))
    _workflow_state.replace_file(path, text.encode())
    return path


def include(config: Path) -> tuple[Path, bool]:
    """Put our Include of *config* on top of ~/.ssh/config, keeping its link, mode and
    other bytes. Return that file and whether it changed."""
    path = Path.home() / ".ssh" / "config"
    try:
        target = path.resolve()
        try:
            before, mode = target.read_bytes(), target.stat().st_mode & 0o777
        except FileNotFoundError:
            before, mode = b"", 0o600
        # The first line decides, so once ours is on top the answer stays the same.
        end = b"\r\n" if before.split(b"\n", 1)[0].endswith(b"\r") else b"\n"
        block = end.join(
            [_MARK.encode(), f'Include "{_literal(config)}"'.encode(), b""]
        )
        if before.startswith(block):
            return path, False
        # A global option above the Include would win over ours, so ours moves up.
        content = block + before.replace(block, b"")
        _workflow_state.replace_file(target, content, mode=mode)
    except (OSError, RuntimeError) as exc:
        # Python 3.12 raises RuntimeError, not OSError, for a loop of links.
        reason = getattr(exc, "strerror", None) or exc
        raise _push.PushRefused(f"cannot write {path}: {reason}") from exc
    return path, True


def run(sandbox_id: str, command: list[str]) -> int:
    """Run `ssh` on one sandbox with our config alone, and return its exit code."""
    config = str(write_config())
    # `ssh` also reads options after the host name, until `--`.
    argv = ["ssh", "-F", config, f"{sandbox_id}.sandbox", "--", *command]
    return subprocess.run(argv).returncode
