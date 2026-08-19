"""The boundary between `ge` and `harbor`.

Every harbor interaction goes through this module as a subprocess. That is the
whole architectural commitment of the CLI (SPEC 4): `ge` adds the profile, the
gate, and platform I/O, and shells out for everything else. Importing harbor
would make `ge` co-versioned with it and put us one refactor away from
reimplementing the runner.

Keeping it as a subprocess also means a contributor can drop to plain `harbor`
at any point and lose nothing, which is the portability promise in SPEC 3.1.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path

import typer

from ge_core.harbor.reward_errors import collect_reward_errors
from ge_core.harbor.scoring import NoMainScore, main_score

HARBOR = "harbor"
REWARDKIT = "ge-rewardkit"


class ToolMissing(typer.Exit):
    """Raised when a required external tool is not installed."""


class InvalidRewardFile(ValueError):
    """A reward file exists, but is unreadable or not a numeric reward map."""


class EmptyRewardFile(InvalidRewardFile):
    """A reward file is valid JSON but contains no scored dimensions."""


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
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Invoke `harbor` with *args*.

    Args:
        capture: Capture stdout/stderr instead of streaming them. Streaming is
            the default because harbor's progress output is the useful part of
            a long run, and swallowing it would make `ge run` feel broken.
        check: Raise :class:`typer.Exit` on a non-zero exit code. Off by
            default so callers such as the validity gate can inspect a failure
            and report it in their own terms.
        env: Explicit child environment. ``None`` preserves Harbor's ordinary
            interactive CLI behavior; automated callers must pass a positive
            allowlist before auto-confirming host-variable interpolation.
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
        env=env,
    )
    if check and result.returncode != 0:
        raise typer.Exit(code=result.returncode)
    return result


def bootstrap_env() -> dict[str, str]:
    """Return the non-secret environment an automated Harbor run may inherit.

    Harbor resolves task-controlled ``${VAR}`` interpolation from its ambient
    process environment. The local validity gate is noninteractive and passes
    ``--yes``, so inheriting the complete shell environment there would grant
    a submitted task access to credentials without a meaningful consent
    boundary. Match the worker's reviewed bootstrap policy: Harbor gets only
    the executable search path it needs to start its own tools.
    """
    return {"PATH": os.environ.get("PATH", os.defpath)}


def rewardkit(*args: str, cwd: Path | None = None) -> int:
    """Invoke ticket 016's resilient verifier and return its exit code.

    There is deliberately no fallback to plain ``rewardkit``. Its task-group
    failure boundary can turn a terminal judge error into a missing reward or
    an errored numeric zero. ``ge-rewardkit`` preserves successful dimensions
    and records the failed ones in ``reward-errors.json`` for the gate.
    """
    exe = require(
        REWARDKIT,
        "Install the ge-criteria package, or run inside the platform verifier "
        "image where ge-rewardkit is preinstalled.",
    )
    return subprocess.run([exe, *args], cwd=cwd, text=True).returncode


def read_reward(job_dir: Path, *, trial_dir: Path | None = None) -> dict[str, float]:
    """Find and parse the reward.json a trial produced under *job_dir*.

    Harbor's job layout nests trials by name, and the exact depth has changed
    between versions, so this globs inside the already-resolved latest trial
    rather than hard-coding a path. It never borrows a reward from an older
    successful trial when the latest trial produced only an error sidecar.
    """
    trial = trial_dir or resolve_trial_dir(job_dir)
    direct = trial / "verifier" / "reward.json"
    candidates = (
        [direct] if direct.is_file() else _newest_first(trial.rglob("reward.json"))
    )
    if not candidates:
        raise FileNotFoundError(f"no reward.json found under {job_dir}")

    path = candidates[0]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InvalidRewardFile(f"cannot read {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise InvalidRewardFile(f"{path.name} must contain a JSON object")

    rewards: dict[str, float] = {}
    for name, value in data.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidRewardFile(f"reward {name!r} is not a finite number")
        number = float(value)
        if not math.isfinite(number):
            raise InvalidRewardFile(f"reward {name!r} is not finite")
        rewards[str(name)] = number
    if not rewards:
        raise EmptyRewardFile(f"{path.name} contains no rewards")
    return rewards


def read_reward_errors(
    job_dir: Path, *, trial_dir: Path | None = None
) -> dict[str, dict[str, object]]:
    """Collect every reward-error sidecar belonging to the newest trial."""
    trial = trial_dir or resolve_trial_dir(job_dir)
    return collect_reward_errors(trial)


_TRIAL_RESULT_KEYS = frozenset(
    {
        "trial_name",
        "agent_info",
        "exception_info",
        "verifier_result",
        "step_results",
    }
)


def resolve_trial_dir(job_dir: Path) -> Path:
    """Resolve the newest completed Harbor trial before reading its artifacts."""
    for result_path in _newest_first(job_dir.rglob("result.json")):
        relative = result_path.relative_to(job_dir)
        if "steps" in relative.parts or "verifier" in relative.parts:
            continue
        try:
            payload = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and _TRIAL_RESULT_KEYS.intersection(payload):
            return result_path.parent

    # Unit fixtures and interrupted Harbor versions may lack a result document.
    # In that compatibility case only, anchor to the newest verifier artifact.
    artifacts = _newest_first(
        [
            *job_dir.rglob("reward.json"),
            *job_dir.rglob("reward-errors.json"),
        ]
    )
    if artifacts:
        return _trial_dir_for(artifacts[0], job_dir)
    return job_dir


def _newest_first(paths: Iterable[Path]) -> list[Path]:
    """Materialize paths in descending mtime order."""
    return sorted(paths, key=lambda path: path.stat().st_mtime, reverse=True)


def _trial_dir_for(artifact: Path, job_dir: Path) -> Path:
    """Resolve a reward/sidecar artifact to its containing Harbor trial."""
    relative = artifact.relative_to(job_dir)
    parts = relative.parts
    # Multi-step Harbor layouts may give each step its own result.json. Split
    # at the structural marker before consulting result files so a step can
    # never masquerade as the trial root and hide its siblings' sidecars.
    for marker in ("steps", "verifier"):
        if marker in parts:
            return job_dir.joinpath(*parts[: parts.index(marker)])

    for parent in artifact.parents:
        if parent == job_dir:
            break
        if (parent / "result.json").is_file():
            return parent
    return artifact.parent


#: Re-exported, not defined here. The server-side gate (SPEC 3.4, ticket 010)
#: asks the same two questions of the same reward map from `services/worker`,
#: which cannot import this package -- and a second definition would let a task
#: pass the gate on a laptop and fail it on the server with no way to say which
#: answer was right. `NoMainScore` comes with it so callers keep catching an
#: authoring defect rather than a bare ValueError.
__all__ = [
    "EmptyRewardFile",
    "InvalidRewardFile",
    "NoMainScore",
    "harbor",
    "main_score",
    "read_reward",
    "read_reward_errors",
    "resolve_trial_dir",
    "require",
    "rewardkit",
]
