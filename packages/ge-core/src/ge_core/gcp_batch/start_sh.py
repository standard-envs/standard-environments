"""Run a team package's own `start.sh` where a Batch phase would start Harbor."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import stat
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

import tomlkit

from ge_cli_core import harbor_telemetry_env
from ge_cli_core.repo_manifest import restore_package
from ge_core.gcp_batch.operator_exec import (
    _docker,
    _label,
    _mount,
    _private,
    recover_operator,
)
from ge_core.harbor.evidence import LOCAL_JOBS_SUBDIR
from ge_core.harbor.launcher_inputs import FrozenLauncherInputs, prepare_launcher_inputs
from ge_core.thread_work import joined, shielded_thread

if TYPE_CHECKING:
    from ge_core.ports.runner import JobSpec

logger = logging.getLogger(__name__)

#: The job config's key for a launch from the package's `start.sh`: its `args`, its
#: `env` (a `StartEnv`, logins in the phase's secrets) and the `members` it changes.
START_SH_KEY = "start_sh"

#: The runner image packs its `uv` in the hub runtime; a launcher looks for it on PATH.
_ENTRY = (
    "tar -xf /opt/ge/hub-runtime.tar -C / opt/multi-agent-harness/bin/uv && "
    'PATH="$PATH:/opt/multi-agent-harness/bin" && export PATH && exec ./start.sh "$@"'
)


def start_sh_args(config: Mapping[str, Any]) -> list[str] | None:
    """The arguments a job gives `start.sh`, empty for the default ones; None when the
    job runs Harbor as usual."""
    chosen = config.get(START_SH_KEY)
    return list(chosen.get("args") or []) if isinstance(chosen, Mapping) else None


def literal_start_sh_args(chosen: Mapping[str, Any]) -> list[str] | None:
    """Exact arguments a `start.sh` launch asked for, or None for default flags
    (including legacy saved rows whose `args` defaulted to `[]`)."""
    raw = chosen.get("args")
    if isinstance(raw, list) and (raw or bool(chosen.get("literal_args"))):
        return list(raw)
    return None


@dataclass(frozen=True)
class StartShLaunch:
    """The command that attaches to one job's created launcher container."""

    job_id: UUID
    executable: Path

    def config(self, spec: JobSpec) -> dict[str, Any]:
        """The record kept in `job.yaml`: the launcher builds Harbor's own config."""
        if spec.job_id != self.job_id:
            raise ValueError("start.sh launch does not match this job")
        return {
            "job_name": str(self.job_id),
            "jobs_dir": LOCAL_JOBS_SUBDIR,
            "environment": {"type": "docker"},
            START_SH_KEY: spec.harbor_job_config[START_SH_KEY],
        }


def _restore(
    bundle: Path,
    private: Path,
    jobs: Path,
    *,
    archive_digest: str,
    launcher_inputs: FrozenLauncherInputs | None,
) -> Path:
    """Lay the package out as its author wrote it, its `jobs` in the shipped folder."""
    private.mkdir(mode=0o700)
    for name in ("home", "tmp"):
        (private / name).mkdir(mode=0o700)
    content = private / "content"
    if launcher_inputs is None:
        shutil.copytree(bundle, content, symlinks=True)
    else:
        content = prepare_launcher_inputs(
            bundle,
            private,
            launcher_inputs.declaration,
            task_id=launcher_inputs.declaration.task_id,
            archive_digest=archive_digest,
            members=launcher_inputs.member_values(),
        )
    package = restore_package(content)
    if package == content:
        raise ValueError("this task version has no start.sh")
    script = package / "start.sh"
    # An author who starts it as `bash start.sh` may have stored it without the bit.
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    jobs.mkdir(mode=0o700, parents=True, exist_ok=True)
    (package / LOCAL_JOBS_SUBDIR).symlink_to(jobs, target_is_directory=True)
    return package


def _write_env(package: Path, text: str) -> None:
    """Write the names the run fills to the `.env` the launcher reads, for it alone."""
    if text:
        path = package / ".env"
        path.touch(mode=0o600)
        # `touch` keeps the mode of a `.env` the version already holds. Review findings
        # (that file's other names are lost, or it is a link) shown invalid: an import
        # and `se push` drop `.env`, the run's names replace a hand-uploaded one on
        # purpose, and an upload and the layered store both refuse a link.
        path.chmod(0o600)
        path.write_text(text, encoding="utf-8")


def _write_members(package: Path, members: Mapping[str, Mapping[str, Any]]) -> None:
    """Set each picked agent's fields in this run's own roster, dropping a null one; the
    file's other text stays, and all of it when nothing was picked."""
    if not members:
        return
    path = package / "task" / "task.toml"
    # `Any`, as tomlkit types every lookup as a union with `str`. Review finding
    # (`parse` takes text only) shown invalid: it takes bytes too, as a test here runs.
    document: Any = tomlkit.parse(path.read_bytes())
    for member in document["metadata"]["team"]["members"]:
        for name, value in members.get(member["name"], {}).items():
            if value is None:
                member.pop(name, None)
            else:
                member[name] = value
    path.write_bytes(tomlkit.dumps(document).encode())


async def _create(
    work: Path,
    job_id: UUID,
    bundle: Path,
    image: str,
    args: list[str] | None,
    env: str,
    members: Mapping[str, Mapping[str, Any]],
    grades: bool,
    *,
    archive_digest: str,
    launcher_inputs: FrozenLauncherInputs | None,
) -> StartShLaunch:
    """Create the launcher's container, its folders at the VM's own paths, since the
    Docker daemon it drives resolves every mount there."""
    private = _private(work, job_id)
    jobs = work / "runner" / str(job_id) / LOCAL_JOBS_SUBDIR
    package = await shielded_thread(
        _restore,
        bundle,
        private,
        jobs,
        archive_digest=archive_digest,
        launcher_inputs=launcher_inputs,
    )
    await asyncio.to_thread(_write_env, package, env)
    await asyncio.to_thread(_write_members, package, members)
    environment = {
        **harbor_telemetry_env(),
        "HOME": str(private / "home"),
        "TMPDIR": str(private / "tmp"),
    }
    mounts = (
        _mount(private),
        _mount(jobs),
        "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock",
    )
    # A launcher builds Harbor's config itself, so these are how it learns of ours.
    default = ["--yes", "--job-name", str(job_id)]
    if not grades:
        default.append("--disable-verification")
    argv = default if args is None else args
    container = await joined(
        asyncio.create_task(
            _docker(
                "create",
                # A launcher that is process 1 would ignore Stop's TERM.
                "--init",
                "--label",
                _label(job_id),
                "--log-driver=none",
                *(f"--env={name}={value}" for name, value in environment.items()),
                "--workdir",
                str(package),
                *(arg for mount in mounts for arg in ("--mount", mount)),
                "--entrypoint=/bin/sh",
                image,
                "-c",
                _ENTRY,
                "start.sh",
                *argv,
            )
        )
    )
    if not re.fullmatch("[0-9a-f]{64}", container):
        raise RuntimeError("invalid start.sh container ID")
    # Attached Docker passes on INT and TERM and returns the container's exit status.
    executable = private / "attach"
    executable.write_text(f"#!/bin/sh\nexec docker start --attach {container}\n")
    executable.chmod(0o700)
    return StartShLaunch(job_id, executable)


@asynccontextmanager
async def start_sh_container(
    work: Path,
    job_id: UUID,
    bundle: Path,
    image: str,
    args: list[str] | None,
    env: str = "",
    members: Mapping[str, Mapping[str, Any]] | None = None,
    grades: bool = True,
    *,
    archive_digest: str,
    launcher_inputs: FrozenLauncherInputs | None = None,
) -> AsyncIterator[StartShLaunch]:
    """Hold one launcher container; its package and settings go with it, unshipped.
    *env* is its `.env` text, *members* the picked agents, *grades* off for a grader."""
    await recover_operator(work, job_id)
    completed = False
    try:
        yield await _create(
            work,
            job_id,
            bundle,
            image,
            args,
            env,
            members or {},
            grades,
            archive_digest=archive_digest,
            launcher_inputs=launcher_inputs,
        )
        completed = True
    finally:
        try:
            await joined(asyncio.create_task(recover_operator(work, job_id)))
        except Exception:
            if completed:
                raise
            logger.exception("start.sh cleanup failed during error handling")


def launched_folder(jobs: Path, job_id: UUID) -> Path:
    """The folder a launcher's run writes: the job id's own, or the only one under
    *jobs* when the launcher names its own runs."""
    found = [path for path in jobs.iterdir() if path.is_dir()] if jobs.is_dir() else []
    return found[0] if len(found) == 1 else jobs / str(job_id)


def adopt_job_folder(jobs: Path, job_id: UUID) -> None:
    """Give the only folder a launcher left under *jobs* the job's id, for one that
    names its own runs."""
    # Review finding (a rerun could ship an earlier attempt's folder) shown invalid:
    # Batch reruns a task only after a preemption, on a new machine with an empty disk.
    expected = jobs / str(job_id)
    launched = launched_folder(jobs, job_id)
    if launched != expected:
        launched.rename(expected)
    elif not expected.is_dir() and any(path.is_dir() for path in jobs.glob("*")):
        logger.warning("start.sh left several job folders, none named %s", job_id)
