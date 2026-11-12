"""The step's git: a read-only clone of the target; the actors push with their own sign-in."""

from __future__ import annotations

import os
import subprocess
import time
from base64 import b64encode
from pathlib import Path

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
#: are not wrapped: 50 runs made REST calls on a token minted the same second, none got a 404.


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


def clone(target: Target, token: str, dest: Path) -> None:
    """Clone the target whole, so a copy of it needs no network; the token stays out of its config."""
    argv = ["git", *NO_HOOKS, "clone", "-q", "--no-tags", target.remote, str(dest)]
    done = _with_github(argv, child_env() | git_auth(target, token))
    if done.returncode != 0:
        raise RuntimeError(f"git clone failed: {done.stderr.decode(errors='replace').strip()}")
