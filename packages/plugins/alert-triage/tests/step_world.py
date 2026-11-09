"""A world for the trusted step's tests: a target with a bare origin, the step's clone, and the roles' reports."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from at_support import GRAPH, plugin_root

from ge_core.plugin_step import RoleOutcome, StepContext, StepOutcome
from ge_core.plugin_trigger import load_plugin_function
from ge_core.run_plugins import plugin

ALERT = {
    "gmail_message_id": "m-1",
    "mailbox": "recipient@example.com",
    "sender": "hello@aikido.dev",
    "auth_result": "dmarc=pass header.from=aikido.dev",
    "source": "aikido",
    "source_ref": "52083655",
    "subject": "Critical issue: undici",
    "received_at": "2026-11-08T10:00:00+00:00",
    "text": "Aikido found undici 7.30.0 below the fixed line.",
    "links": ["https://app.aikido.dev/issues/52083655"],
}
DECISION = {
    "verdict": "real",
    "severity": "critical",
    "level": "L2",
    "signals": ["several lockfiles"],
    "packages": ["undici"],
    "affected": ["a.txt"],
    "reason": "Undici copies below the fixed lines.",
}
REPORT = """## Confirmed Facts

- Package: undici. (source: email)

## Decision

real, L2.

## Plan

1. Change a.txt.

## Summary

One copy needs the fix.
"""


def step_module(name: str = "") -> Any:
    """The plugin's `src` package as the platform loads it, or its submodule `name` (`step.ending`)."""
    found = plugin("alert-triage", plugin_root())
    function = load_plugin_function(found, "src:after")
    root = function.__module__.split(".")[0]
    return importlib.import_module(f"{root}.{name}") if name else sys.modules[root]


def git(path: Path, *args: str) -> str:
    """Run git in `path` with a fixed identity; return its output."""
    done = subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


@dataclass
class World:
    """Everything an `after` run touches."""

    tmp: Path
    origin: Path
    ctx: StepContext
    target: Any

    @property
    def clone(self) -> Path:
        """The step's own clone."""
        return self.ctx.work / "repo"

    def report(
        self, role: str, files: dict[str, str | bytes], *, ran: bool = True, error: str | None = None
    ) -> RoleOutcome:
        """A role that ended, with a report folder holding `files`."""
        folder = self.tmp / "reports" / role
        folder.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(content if isinstance(content, bytes) else content.encode())
        return RoleOutcome(
            role, ran=ran, exit_code=0 if ran else None, error=error, report=folder.resolve(), scanned=frozenset(files)
        )

    def change(self, path: str = "a.txt", text: str = "two\n") -> bytes:
        """The patch an actor would leave: a change to `path`, as `git diff --binary` writes it."""
        scratch = Path(tempfile.mkdtemp(dir=self.tmp)) / "scratch"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(scratch)], check=True)
        (scratch / path).parent.mkdir(parents=True, exist_ok=True)
        (scratch / path).write_text(text)
        git(scratch, "add", "-A")
        return subprocess.run(
            ["git", "-C", str(scratch), "diff", "--cached", "--binary"], capture_output=True, check=True
        ).stdout

    def outcome(self, **roles: RoleOutcome) -> StepOutcome:
        """Every role as it ended; a role not given never ran."""
        order = ("triage", "executor")
        return StepOutcome({name: roles.get(name, RoleOutcome(name)) for name in order})


def make_world(tmp: Path) -> World:
    """A bare origin with `main`, the step's clone of it, the staged alert, and the real smoke target."""
    from alert_triage.targets import load_target

    origin = tmp / "origin.git"
    seed = tmp / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    (seed / "a.txt").write_text("one\n")
    (seed / ".githooks").mkdir()
    (seed / ".github/workflows").mkdir(parents=True)
    (seed / ".github/workflows/ci.yml").write_text("name: ci\n")
    (seed / ".githooks/pre-push").write_text(f"touch {tmp}/gate-ran\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "base")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    work, inputs = tmp / "work", tmp / "inputs"
    work.mkdir()
    inputs.mkdir()
    subprocess.run(["git", "clone", "-q", str(origin), str(work / "repo")], check=True)
    (inputs / "event.json").write_text(json.dumps(ALERT))
    ctx = StepContext("alert-triage", uuid4(), ("x",), "proj", lambda: "google-token", inputs, work)
    target = replace(load_target(GRAPH / "targets/ge-smoke-target.toml"), remote=str(origin))
    return World(tmp, origin, ctx, target)
