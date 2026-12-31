"""Run Harbor as a subprocess so tasks remain portable to plain Harbor."""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterable, Iterator, Mapping
from functools import partial
from pathlib import Path
from typing import Any

import typer

from ge_cli_core import harbor_telemetry_env
from ge_cli_core.credential_channel import (
    RoleCredentialChannel,
    read_role_credential_channel,
)
from ge_cli_core.gate import GateRung
from ge_cli_core.harbor.reward_errors import collect_reward_errors
from ge_cli_core.harbor.safe_read import (
    ConfinedReadRefusedError,
    entry_present,
    read_confined_text,
    resolve_chosen_root,
)
from ge_cli_core.harbor.scoring import NoMainScore, main_score
from ge_cli_core.harbor.seat_scores import team_rewards
from ge_cli_core.harbor.supervisor import PROCESS_GROUP_GRACE_SECONDS
from ge_cli_core.models.credential import (
    PROVIDER_CREDENTIAL_ENV_NAMES,
    PROVIDER_ENV_SURFACE,
)
from ge_cli_core.models.job_env import (
    effort_selector,
    refused_job_env_selector_names,
    with_default_judge_effort,
)

HARBOR = "harbor"
REWARDKIT = "ge-rewardkit"
# Harbor's precedence: reward.json first, else its one-number reward.txt.
REWARD_FILES = ("reward.json", "reward.txt")
REWARD_FILES_TEXT = " or ".join(REWARD_FILES)
_AGENT_WRITABLE_SUBDIRS = frozenset({"agent", "artifacts"})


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


def _run_until_harbor_exits(
    command: list[str], *, capture_output: bool = False, **kwargs: Any
) -> subprocess.CompletedProcess[str]:
    """`subprocess.run` for Harbor, except Ctrl-C waits up to the kill grace for
    Harbor's own clean-up; `run` would kill it 0.25 s later."""
    pipe = subprocess.PIPE if capture_output else None
    with subprocess.Popen(
        command, stdout=pipe, stderr=pipe, text=True, **kwargs
    ) as process:
        try:
            stdout, stderr = process.communicate()
        except KeyboardInterrupt:
            # The terminal sent Harbor this SIGINT too, and a second one cuts its
            # clean-up short, so only a Harbor still up after the grace gets ours.
            ask = signal.SIGINT if os.name == "posix" else signal.SIGTERM
            for stop in (partial(process.send_signal, ask), process.kill):
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.communicate(timeout=PROCESS_GROUP_GRACE_SECONDS)
                    break
                stop()
            raise
        except BaseException:
            process.kill()
            raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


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
            a long run, and swallowing it would make `se run` feel broken.
        check: Raise :class:`typer.Exit` on a non-zero exit code. Off by
            default so callers such as the validity gate can inspect a failure
            and report it in their own terms.
        env: Explicit child environment. ``None`` preserves Harbor's ordinary
            interactive CLI behavior. Generic callers may not auto-confirm
            host-variable interpolation; use ``secure_gate_run`` so consent,
            the positive bootstrap allowlist, and role channels stay coupled.
    """
    if "--yes" in args:
        raise ValueError("automated Harbor consent is restricted to secure_gate_run")
    exe = require(
        HARBOR,
        "Install it with: uv tool install harbor  (see https://harborframework.com)",
    )
    result = _run_until_harbor_exits(
        [exe, *args], cwd=cwd, capture_output=capture, env=env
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
    its tools' search path and its usage-report switch.
    """
    return {"PATH": os.environ.get("PATH", os.defpath), **harbor_telemetry_env()}


def _write_private_channel(path: Path, channel: RoleCredentialChannel) -> Path | None:
    if not channel:
        return None
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(channel.to_payload(), stream)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def secure_gate_run(
    *,
    task_dir: Path,
    rung: GateRung,
    jobs_dir: Path,
    judge: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    judge_env_file: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one gate rung through PR4's role-isolated Harbor supervisor.

    This is the only CLI boundary allowed to auto-confirm Harbor's host-env
    prompt. The supervisor owns ``--yes`` and receives a fixed bootstrap env;
    reviewed selectors and provider material enter only through its verifier
    channel, so a future caller cannot accidentally pair consent with ambient
    shell credentials.
    """
    harbor_bin = str(
        Path(
            require(
                HARBOR,
                "Install it with: uv tool install harbor  "
                "(see https://harborframework.com)",
            )
        ).resolve(strict=True)
    )
    selectors = {
        name: value
        for name, value in (
            ("REWARDKIT_JUDGE", judge),
            ("REWARDKIT_MODEL", model),
        )
        if value is not None
    }
    if effort is not None:
        if judge is None:
            raise ValueError("--judge-effort needs --judge")
        name = effort_selector(judge)
        if name is None:
            raise ValueError(f"judge {judge!r} takes no --judge-effort")
        selectors[name] = effort
    # The level a launch would fill, so the local gate runs the judge as the app does.
    selectors = with_default_judge_effort(selectors) or {}
    refused = sorted(refused_job_env_selector_names(selectors))
    if refused:
        raise ValueError("unsupported judge selectors: " + ", ".join(refused))

    credentials = RoleCredentialChannel()
    if judge_env_file is not None:
        credentials = read_role_credential_channel(judge_env_file)
        refused_credentials = sorted(
            (set(credentials.env) - PROVIDER_CREDENTIAL_ENV_NAMES)
            | (set(credentials.unset) - PROVIDER_ENV_SURFACE)
        )
        if refused_credentials:
            raise ValueError(
                "unsupported judge credential names: " + ", ".join(refused_credentials)
            )
    verifier_channel = RoleCredentialChannel(
        env={**credentials.env, **selectors}, unset=credentials.unset
    )

    launch_dir = jobs_dir / ".ge-launch"
    launch_dir.mkdir(mode=0o700)
    os.chmod(launch_dir, 0o700)
    config_path = launch_dir / "job.json"
    config_path.write_text(
        json.dumps(
            {
                "n_attempts": 1,
                "agents": [{"name": rung.value}],
                "tasks": [{"path": str(task_dir.resolve())}],
                "jobs_dir": str(jobs_dir.resolve()),
            }
        )
    )
    channel_path = _write_private_channel(
        launch_dir / "verifier-channel.json", verifier_channel
    )
    if channel_path is None:
        # Free programmatic rungs have no secret role material to isolate. Run
        # their ordinary tasks[].path config through stock Harbor directly;
        # the fixed bootstrap environment still prevents task-controlled host
        # interpolation from inheriting ambient credentials. The supervisor is
        # reserved for the credential-bearing path it exists to protect.
        return _run_until_harbor_exits(
            [harbor_bin, "run", "--config", str(config_path), "--yes"],
            cwd=launch_dir,
            env=bootstrap_env(),
            capture_output=True,
        )

    log_path = launch_dir / "harbor.log"
    exit_path = launch_dir / "exit-code"
    # The supervisor ships in ge-cli-core, so a standalone install runs it too; with no
    # worker hooks it writes JSON, which Harbor reads by the `.json` link's suffix.
    command = [
        sys.executable,
        "-m",
        "ge_cli_core.harbor.supervisor",
        "--harbor-bin",
        harbor_bin,
        "--config",
        str(config_path),
        "--runtime-config",
        str(launch_dir / ".runtime-job.json"),
        "--ephemeral",
        "--log",
        str(log_path),
        "--exit-code",
        str(exit_path),
    ]
    if channel_path is not None:
        command.extend(("--verifier-channel", str(channel_path)))
    try:
        # Review finding shown invalid: neither `hold_forwarded_signals` nor a longer
        # wait belongs here. On Ctrl-C `run` SIGKILLs the supervisor, so no receipt is
        # read, and Harbor, in its own session, has the forwarded SIGINT to clean up on.
        supervisor = subprocess.run(
            command,
            cwd=launch_dir,
            env=bootstrap_env(),
            text=True,
            capture_output=True,
        )
    finally:
        if channel_path is not None:
            channel_path.unlink(missing_ok=True)
    if supervisor.returncode != 0 or not exit_path.is_file():
        code = supervisor.returncode or 1
        output = "credential-safe Harbor supervisor failed"
    else:
        try:
            code = int(exit_path.read_text().strip())
        except (OSError, ValueError):
            code = 1
        output = log_path.read_text(errors="replace") if log_path.is_file() else ""
    return subprocess.CompletedProcess(command, code, output, "")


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


def _pick_verifier_reward(verifier: Path) -> Path | None:
    """Pick *verifier*'s reward file by precedence, keeping symlink refusal."""
    for name in REWARD_FILES:
        if entry_present(verifier / name):
            return verifier / name
    if verifier.is_symlink():
        return verifier / REWARD_FILES[0]
    return None


def _is_agent_writable_artifact(path: Path, root: Path) -> bool:
    """Whether *path* sits inside agent/ or artifacts/, skipping step names."""
    dirs = path.relative_to(root).parts[:-1]
    index = 0
    while index < len(dirs):
        part = dirs[index]
        if part == "steps":
            index += 2
            continue
        if part in _AGENT_WRITABLE_SUBDIRS:
            return True
        index += 1
    return False


def _find_reward_file(trial: Path) -> Path | None:
    """Pick *trial*'s reward from verifier/, steps/*/verifier/, or a bare root;
    in one folder reward.json beats reward.txt, as it does for Harbor."""
    direct = _pick_verifier_reward(trial / "verifier")
    if direct is not None:
        return direct
    steps_dir = trial / "steps"
    if steps_dir.is_symlink():
        return steps_dir / REWARD_FILES[0]
    step_candidates: list[Path] = []
    if steps_dir.is_dir():
        for step_dir in sorted(steps_dir.iterdir()):
            if step_dir.is_symlink():
                return step_dir / "verifier" / REWARD_FILES[0]
            if not step_dir.is_dir():
                continue
            step_verifier = step_dir / "verifier"
            matched = [
                step_verifier / name
                for name in REWARD_FILES
                if entry_present(step_verifier / name)
            ]
            if matched:
                step_candidates.extend(matched)
            elif step_verifier.is_symlink():
                return step_verifier / REWARD_FILES[0]
    if step_candidates:
        found = _newest_first(step_candidates)
        beside = found[0].with_name(REWARD_FILES[0])
        return beside if entry_present(beside) else found[0]
    for name in REWARD_FILES:
        if entry_present(trial / name):
            return trial / name
    return None


def read_reward(job_dir: Path, *, trial_dir: Path | None = None) -> dict[str, float]:
    """The team's rewards in the newest trial's reward.json, else Harbor's one-number
    reward.txt, never borrowing from an older trial when the latest has none."""
    try:
        base = resolve_chosen_root(job_dir)
    except ConfinedReadRefusedError as exc:
        raise InvalidRewardFile(f"cannot read {job_dir.name}: {exc}") from exc
    if trial_dir is not None:
        if trial_dir == job_dir:
            trial = base
        elif trial_dir.is_relative_to(job_dir):
            trial = base / trial_dir.relative_to(job_dir)
        else:
            trial = trial_dir
    else:
        trial = resolve_trial_dir(base)
    read_root = base if trial.is_relative_to(base) else trial
    path = _find_reward_file(trial)
    if path is None:
        raise FileNotFoundError(f"no {REWARD_FILES_TEXT} found under {job_dir}")

    try:
        text = read_confined_text(path, root=read_root, encoding="utf-8")
        data = {"reward": float(text)} if path.suffix == ".txt" else json.loads(text)
    except (OSError, ValueError) as exc:
        raise InvalidRewardFile(f"cannot read {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise InvalidRewardFile(f"{path.name} must contain a JSON object")

    team = team_rewards(data)
    rewards: dict[str, float] = {}
    for name, value in data.items():
        # Harbor reads a JSON true as 1.0, so a declared seat value may be one.
        if (isinstance(value, bool) and name in team) or not isinstance(
            value, (int, float)
        ):
            raise InvalidRewardFile(
                f"{path.name}: reward {name!r} is not a finite number"
            )
        number = float(value)
        if not math.isfinite(number):
            raise InvalidRewardFile(f"{path.name}: reward {name!r} is not finite")
        rewards[str(name)] = number
    rewards = dict(team_rewards(rewards))
    if not rewards:
        raise EmptyRewardFile(f"{path.name} contains no rewards")
    return rewards


def read_reward_errors(
    job_dir: Path, *, trial_dir: Path | None = None
) -> dict[str, dict[str, object]]:
    """Collect every reward-error sidecar belonging to the newest trial."""
    try:
        base = resolve_chosen_root(job_dir)
    except ConfinedReadRefusedError:
        return {}
    if trial_dir is not None:
        trial = (
            base / trial_dir.relative_to(job_dir)
            if trial_dir.is_relative_to(job_dir)
            else trial_dir
        )
    else:
        trial = resolve_trial_dir(base)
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


_NON_TRIAL_RESULT_SUBDIRS = _AGENT_WRITABLE_SUBDIRS | frozenset({"steps", "verifier"})


def _iter_trial_results(base: Path) -> Iterator[tuple[Path, bool]]:
    """Yield newest-first ``(trial_dir, refused)`` for trial-level ``result.json``."""
    # Review finding shown invalid: a linked trial directory needs no handling.
    # Harbor creates each trial directory on the host and mounts only agent,
    # verifier and artifacts from inside it, so a task cannot replace one;
    # rglob does not follow such a link either.
    for result_path in _newest_first(base.rglob("result.json")):
        relative = result_path.relative_to(base)
        if _NON_TRIAL_RESULT_SUBDIRS.intersection(relative.parts):
            continue
        try:
            payload = json.loads(
                read_confined_text(result_path, root=base, encoding="utf-8")
            )
        except ConfinedReadRefusedError:
            yield result_path.parent, True
            continue
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and _TRIAL_RESULT_KEYS.intersection(payload):
            yield result_path.parent, False


def resolve_trial_dir(job_dir: Path) -> Path:
    """Resolve the newest completed Harbor trial before reading its artifacts."""
    try:
        base = resolve_chosen_root(job_dir)
    except ConfinedReadRefusedError:
        return job_dir
    for trial_dir, _refused in _iter_trial_results(base):
        # Keep a refused result.json as the newest selection boundary so
        # read_reward never borrows a reward from an older completed trial.
        return trial_dir

    # Unit fixtures and interrupted Harbor versions may lack a result document.
    # In that compatibility case only, anchor to the newest verifier artifact.
    artifacts = _newest_first(
        path
        for name in (*REWARD_FILES, "reward-errors.json")
        for path in base.rglob(name)
        if not _is_agent_writable_artifact(path, base)
    )
    if artifacts:
        return _trial_dir_for(artifacts[0], base)
    return base


def resolve_trial_dirs(job_dir: Path) -> tuple[Path, ...]:
    """Resolve completed Harbor trial roots, newest first."""
    try:
        base = resolve_chosen_root(job_dir)
    except ConfinedReadRefusedError:
        return ()
    return tuple(
        trial_dir for trial_dir, refused in _iter_trial_results(base) if not refused
    )


def _newest_first(paths: Iterable[Path]) -> list[Path]:
    """Materialize paths in descending mtime order without following symlinks."""
    return sorted(paths, key=lambda path: path.lstat().st_mtime, reverse=True)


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


#: Re-export the shared score interpretation so local and server gates agree.
#: `NoMainScore` identifies an authoring defect.
__all__ = [
    "EmptyRewardFile",
    "InvalidRewardFile",
    "NoMainScore",
    "harbor",
    "main_score",
    "read_reward",
    "read_reward_errors",
    "resolve_trial_dir",
    "resolve_trial_dirs",
    "require",
    "rewardkit",
    "secure_gate_run",
]
