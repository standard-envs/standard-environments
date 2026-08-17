"""The boundary between `ng` and `harbor`.

Every harbor interaction goes through this module as a subprocess. That is the
whole architectural commitment of the CLI (SPEC 4): `ng` adds the profile, the
gate, and platform I/O, and shells out for everything else. Importing harbor
would make `ng` co-versioned with it and put us one refactor away from
reimplementing the runner.

Keeping it as a subprocess also means a contributor can drop to plain `harbor`
at any point and lose nothing, which is the portability promise in SPEC 3.1.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import typer

HARBOR = "harbor"
REWARDKIT = "rewardkit"


class ToolMissing(typer.Exit):
    """Raised when a required external tool is not installed."""


def require(tool: str, install_hint: str) -> str:
    """Return the resolved path to *tool*, or exit with an actionable message."""
    found = shutil.which(tool)
    if found is None:
        typer.secho(
            f"error: `{tool}` was not found on PATH.\n  {install_hint}",
            fg=typer.colors.RED,
            err=True,
        )
        raise ToolMissing(code=127)
    return found


def harbor(
    *args: str,
    cwd: Path | None = None,
    capture: bool = False,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Invoke `harbor` with *args*.

    Args:
        capture: Capture stdout/stderr instead of streaming them. Streaming is
            the default because harbor's progress output is the useful part of
            a long run, and swallowing it would make `ng run` feel broken.
        check: Raise :class:`typer.Exit` on a non-zero exit code. Off by
            default so callers such as the validity gate can inspect a failure
            and report it in their own terms.
    """
    exe = require(
        HARBOR,
        "Install it with: uv tool install harbor  (see https://harborframework.com)",
    )
    result = subprocess.run(
        [exe, *args],
        cwd=cwd,
        text=True,
        capture_output=capture,
    )
    if check and result.returncode != 0:
        raise typer.Exit(code=result.returncode)
    return result


def rewardkit(*args: str, cwd: Path | None = None) -> int:
    """Invoke `rewardkit` with *args* and return its exit code.

    Prefers a `rewardkit` already on PATH -- which is the case inside the
    platform verifier image, where the point is to avoid a network install --
    and falls back to `uvx` only outside it.
    """
    exe = shutil.which(REWARDKIT)
    if exe is not None:
        command = [exe, *args]
    else:
        uvx = require(
            "uvx",
            "Install uv (https://docs.astral.sh/uv), or run inside the "
            "ge-verifier image where rewardkit is preinstalled.",
        )
        command = [uvx, "--from", "harbor-rewardkit", REWARDKIT, *args]

    return subprocess.run(command, cwd=cwd, text=True).returncode


def read_reward(job_dir: Path) -> dict[str, float]:
    """Find and parse the reward.json a trial produced under *job_dir*.

    Harbor's job layout nests trials by name, and the exact depth has changed
    between versions, so this globs rather than hard-coding a path. The most
    recently written file wins, which is the trial that just ran.
    """
    candidates = sorted(
        job_dir.rglob("reward.json"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    if not candidates:
        raise FileNotFoundError(f"no reward.json found under {job_dir}")

    data = json.loads(candidates[0].read_text())
    return {k: float(v) for k, v in data.items() if isinstance(v, (int, float))}


def main_score(rewards: dict[str, float]) -> float:
    """Extract the score harbor treats as *the* reward.

    Rewardkit names the aggregate `reward` when a root `tests/reward.toml`
    defines one. Without that, a single-dimension task has exactly one key and
    it is unambiguous. More than one dimension and no aggregate is an authoring
    gap, so it raises rather than guessing which dimension the gate should use.
    """
    if "reward" in rewards:
        return rewards["reward"]
    if len(rewards) == 1:
        return next(iter(rewards.values()))
    raise ValueError(
        f"cannot pick a main score from {sorted(rewards)}; add a [[reward]] "
        f'table named "reward" to tests/reward.toml'
    )
