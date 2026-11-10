"""The step's git: a read-only clone, a patch applied to it, and a push of the result from a clean repository."""

from __future__ import annotations

import os
import subprocess
import time
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory

from ..graph.alert_triage.layout import PASSED_TO_CHILD
from ..graph.alert_triage.targets import Target

#: Git reads no system or user config and runs no hook of the repository it works in.
ISOLATED = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"}
NO_HOOKS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
#: A clone half a second after its token was minted got "Repository not found" (2026-11-09,
#: analysis 97dfaf36) while runs either side cloned; these seconds are waited before each retry.
FRESH_TOKEN_WAITS = (2.0, 5.0)
# polling-allowed: retry _with_github failure-only backoff, two waits after GitHub's not-found answer
#: The words are GitHub's own `remote:` line, so the local locale does not change them. REST calls
#: are not wrapped: 50 runs called `find_open` on a write token minted the same second, none got a 404.


def _with_github(argv: list[str], env: dict[str, str], *, text: bool = False) -> subprocess.CompletedProcess:
    """Run one git command that reaches GitHub, retrying while GitHub does not yet know the token's repository."""
    for wait in (*FRESH_TOKEN_WAITS, None):
        done = subprocess.run(argv, capture_output=True, env=env, text=text)
        stderr = done.stderr if text else done.stderr.decode(errors="replace")
        if done.returncode == 0 or wait is None or "Repository not found" not in stderr:
            return done
        time.sleep(wait)
    raise AssertionError("unreachable")  # the last pass always returns


def child_env() -> dict[str, str]:
    """The short list of variables a git child gets, so no token in the environment reaches it."""
    return {name: os.environ[name] for name in PASSED_TO_CHILD if name in os.environ} | ISOLATED


def git_auth(target: Target, token: str) -> dict[str, str]:
    """Return the environment that gives one git command the token and writes it nowhere."""
    basic = b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{target.remote}.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
    }


def run(repo: Path, *args: str, env: dict[str, str] | None = None, stdin: bytes | None = None) -> bytes:
    """Run one git command in `repo` with no hook, and return its output; a failure raises with git's words."""
    done = subprocess.run(
        ["git", *NO_HOOKS, "-C", str(repo), *args], capture_output=True, input=stdin, env=env or child_env()
    )
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def clone(target: Target, token: str, dest: Path) -> None:
    """Clone the target whole, so a copy of it needs no network; the token stays out of its config."""
    argv = ["git", *NO_HOOKS, "clone", "-q", "--no-tags", target.remote, str(dest)]
    done = _with_github(argv, child_env() | git_auth(target, token))
    if done.returncode != 0:
        raise RuntimeError(f"git clone failed: {done.stderr.decode(errors='replace').strip()}")


def push(clone_dir: Path, head: str, branch: str, target: Target, token: str, scratch: Path) -> str | None:
    """Push `head` from a clean bare repository to the target's own URL; return git's error, or None.
    The token only meets a repository nothing else has touched."""
    ref = f"refs/heads/{branch}"
    with TemporaryDirectory(dir=scratch, prefix="push-") as fresh:
        clean = Path(fresh) / "push.git"
        local = (
            ["git", "init", "-q", "--bare", "--template=", str(clean)],
            ["git", "-C", str(clean), "fetch", "-q", "--no-tags", str(clone_dir), f"{head}:{ref}"],
        )
        for argv in local:
            done = subprocess.run(argv, capture_output=True, env=child_env(), text=True)
            if done.returncode != 0:
                return done.stderr.strip()
        argv = ["git", "-C", str(clean), "push", "-q", target.remote, ref]
        done = _with_github(argv, child_env() | git_auth(target, token), text=True)
    return done.stderr.strip() if done.returncode != 0 else None
