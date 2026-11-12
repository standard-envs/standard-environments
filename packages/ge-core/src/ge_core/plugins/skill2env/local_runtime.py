"""Local two-phase supervisor; only the creator receives a native login mount."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from harbor.environments.docker.docker import DockerEnvironment
from harbor.environments.docker.utils import default_docker_platform

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import materialise_bundle
from ge_core.config import Skill2EnvSettings
from ge_core.gcp_batch.egress import (
    VM_PLATFORM,
    sidecar_context_path,
    sidecar_local_name,
)
from ge_core.harbor.image_build import cleanup_image_builds
from ge_core.harbor.source_network import (
    BuildNetwork,
    BuildNetworkPolicy,
    build_network_policy,
)
from ge_core.harbor_runtime import signal_runtime, write_launch_intent
from ge_core.plugins.skill2env.contracts import GenerationInput
from ge_core.plugins.skill2env.local_runner import (
    LocalConversionState,
    job_lock,
    save_state,
    write_private,
)
from ge_core.plugins.skill2env.runtime import (
    SecuredHarborTrialRunner,
    archive_candidates,
    docker_command,
    extract_candidates,
    native_auth_rotation,
)
from ge_core.ports.runner import RunHandle, RunStatus


async def cleanup(root: Path, job_id: UUID) -> None:
    """Remove only this conversion's creator, Harbor, build and egress resources."""
    labeled = await docker_command(
        "ps", "-aq", "--filter", f"label=ge.skill2env.job-id={job_id}"
    )
    trials = await docker_command(
        "ps", "-aq", "--filter", f"name=generation-{job_id.hex}-"
    )
    containers = list(dict.fromkeys((labeled + "\n" + trials).split()))
    if containers:
        await docker_command("rm", "-f", *containers)
    for resource in ("network", "volume"):
        owned = await docker_command(
            resource,
            "ls",
            "--quiet",
            "--filter",
            f"name=generation-{job_id.hex}-",
        )
        if owned.split():
            await docker_command(resource, "rm", *owned.split())
    for state in (
        root / "generation" / "creator-build-state",
        *(root / "validation" / "audit").glob("*/harbor/build-state"),
    ):
        await cleanup_image_builds(state)
    network = BuildNetwork(
        "ge-s2e-local-" + job_id.hex, root / "network", BuildNetworkPolicy("none")
    )
    await network.close(docker_command)


async def run_phase(root: Path, phase: str) -> None:
    """Scope Harbor's sidecar alias to this dedicated process's frozen image pin."""
    control = json.loads((root / "policy.json").read_text())
    sidecar = control["egress_sidecar_image"]
    policy = Skill2EnvSettings.model_validate(control["settings"])
    if "egress_sidecar_image" in policy.missing(egress_sidecar_image=sidecar):
        raise ValueError("immutable egress_sidecar_image required")
    original = sidecar_context_path()
    context = root / "sidecar-context"
    shutil.copytree(original, context, dirs_exist_ok=True)
    write_private(context / "ge-image-reference", sidecar)
    DockerEnvironment._EGRESS_CONTROL_SIDECAR_CONTEXT_PATH = context
    try:
        await _run_phase(root, phase, control)
    finally:
        DockerEnvironment._EGRESS_CONTROL_SIDECAR_CONTEXT_PATH = original


async def _run_phase(root: Path, phase: str, control: dict) -> None:
    """Materialize bounded input and run exactly one credential-scoped phase."""
    from ge_core.plugins.skill2env._upstream.buildaudit import BuildAuditor
    from ge_core.plugins.skill2env.creator_image import creator_image
    from ge_core.plugins.skill2env.engine import (
        generate_candidates,
        validate_candidates,
    )

    request = GenerationInput.model_validate_json((root / "request.json").read_text())
    policy = Skill2EnvSettings.model_validate(control["settings"])
    networks = {
        name: build_network_policy(
            {"mode": "allowlist" if hosts else "none", "allowed_hosts": hosts}
        )
        for name in ("generation_allowed_hosts", "build_allowed_hosts")
        for hosts in (getattr(policy, name),)
    }
    storage = LocalFileStorage(Path(control["storage_root"]))
    work = root / phase
    work.mkdir(mode=0o700, exist_ok=True)
    source = await materialise_bundle(
        storage, request.source.manifest_digest, work / "source-cache"
    )
    shutil.copytree(source, work / "source", dirs_exist_ok=True)
    candidates = work / "candidates"
    if phase == "validation" and (root / "credential/auth.json").exists():
        raise ValueError("validation started before creator credential cleanup")
    if phase not in ("generation", "validation"):
        raise ValueError("unsupported local conversion phase")
    sidecar = control["egress_sidecar_image"]
    await docker_command("pull", "--platform", VM_PLATFORM, sidecar, timeout=900)
    aliases = {
        sidecar_local_name(),
        sidecar_local_name(await default_docker_platform()),
    }
    for alias in sorted(aliases):
        await docker_command("tag", sidecar, alias)
    if phase == "generation":
        auth = root / "credential" / "auth.json"
        network_root = root / "network"
        network_root.mkdir(mode=0o700, exist_ok=True)
        network = BuildNetwork(
            "ge-s2e-local-" + request.job_id.hex,
            network_root,
            networks["generation_allowed_hosts"],
        )
        try:
            await network.start(docker_command)
            flags = [
                "--label",
                f"ge.skill2env.job-id={request.job_id}",
                "--network",
                "container:" + network.owner,
                "--cap-drop",
                "ALL",
                "--pids-limit",
                "512",
                "--memory",
                str(policy.memory_mb // policy.max_parallel_workers) + "m",
                "--cpus",
                str(policy.cpus / policy.max_parallel_workers),
                "--security-opt",
                "no-new-privileges",
            ]
            for name, value in network.container_environment().items():
                flags.extend(["--env", name + "=" + value])
            async with creator_image(
                work,
                policy.codex_image,
                cpus=policy.cpus,
                memory_mb=policy.memory_mb,
                build_allowed_hosts=policy.build_allowed_hosts,
            ) as image:
                candidates = await asyncio.to_thread(
                    generate_candidates,
                    request,
                    auth,
                    work,
                    container_args=tuple(flags),
                    generator_image=image,
                    max_parallel_workers=policy.max_parallel_workers,
                )
            archive = await asyncio.to_thread(archive_candidates, candidates)
            target = root / "candidates.tar.gz"
            target.write_bytes(archive)
            target.chmod(0o600)
        finally:
            await network.close(docker_command)
    elif phase == "validation":
        if request.revalidate_archive_digest:
            task_folder = f"generation-{request.job_id.hex}-v0"
            task = await materialise_bundle(
                storage, request.revalidate_archive_digest, work / "task-cache"
            )
            shutil.copytree(task, candidates / task_folder)
            (candidates / "inventory.json").write_text(
                json.dumps(
                    {
                        "job_id": str(request.job_id),
                        "owner_id": request.owner_id,
                        "source_bundle_digest": request.source.bundle_digest,
                        "attempts": [
                            {"variant": 0, "status": "candidate", "path": task_folder}
                        ],
                    }
                )
            )
        else:
            extract_candidates((root / "candidates.tar.gz").read_bytes(), candidates)
        result = await validate_candidates(
            request,
            work,
            candidates,
            storage,
            auditor=BuildAuditor(trial_runner=SecuredHarborTrialRunner()),
            build_allowed_hosts=tuple(policy.build_allowed_hosts),
            run_trials=request.revalidate_task_id is not None,
        )
        write_private(root / "result.json", result.model_dump_json())


def finish_creator_login(root: Path) -> None:
    """Preserve validated rotation durably before removing the creator's mount."""
    with job_lock(root):
        credentials = root / "credential"
        original = credentials / "original.json"
        auth = credentials / "auth.json"
        pending = credentials / "rotation-pending.json"
        if (
            not auth.exists()
            and not pending.exists()
            and (credentials / "rotated.json").exists()
        ):
            return
        source = auth if auth.exists() else pending
        rotation = native_auth_rotation(
            original.read_text() if original.exists() else None, source
        )
        if rotation is None:
            shutil.rmtree(credentials, ignore_errors=True)
            return
        if source == auth:
            write_private(pending, rotation.decode())
        auth.unlink(missing_ok=True)
        write_private(credentials / "rotated.json", rotation.decode())
        pending.unlink(missing_ok=True)


def remove_creator_mount(root: Path) -> None:
    """Remove usable login unless it is the sole validated rotation recovery copy."""
    credentials = root / "credential"
    auth = credentials / "auth.json"
    original = credentials / "original.json"
    if (
        native_auth_rotation(original.read_text() if original.exists() else None, auth)
        is None
    ):
        auth.unlink(missing_ok=True)


async def finalize_cleanup(root: Path, state: LocalConversionState) -> RunHandle:
    """Retain the intended outcome until login finalization and owned teardown pass."""
    with job_lock(root):
        current = RunHandle.model_validate_json((root / "handle.json").read_text())
        if current.status not in (RunStatus.PENDING, RunStatus.RUNNING):
            return current
        if state.cleanup_status is None:
            state.cleanup_status = state.status
            state.status = RunStatus.RUNNING
            save_state(root, state)
    try:
        try:
            finish_creator_login(root)
        finally:
            try:
                remove_creator_mount(root)
            finally:
                await cleanup(root, state.job_id)
    except Exception:
        with job_lock(root):
            current = RunHandle.model_validate_json((root / "handle.json").read_text())
            return (
                current
                if current.status not in (RunStatus.PENDING, RunStatus.RUNNING)
                else save_state(root, state)
            )
    with job_lock(root):
        if (
            state.cleanup_status is RunStatus.SUCCEEDED
            and (root / "cancel_requested").exists()
        ):
            state.cleanup_status, state.error = RunStatus.CANCELLED, None
        state.status = state.cleanup_status
        state.cleanup_status = None
        return save_state(root, state)


def supervise(root: Path) -> None:
    """Launch distinct phases and retain cancellation until cleanup has completed."""
    handle = RunHandle.model_validate_json((root / "handle.json").read_text())
    state = LocalConversionState.model_validate_json(handle.external_ref or "")
    policy = Skill2EnvSettings.model_validate(
        json.loads((root / "policy.json").read_text())["settings"]
    )
    deadline = time.monotonic() + policy.max_run_seconds
    child: subprocess.Popen | None = None

    def request_cancel(_signum: int, _frame: object) -> None:
        """Record shutdown intent without bypassing the resource cleanup path."""
        write_private(root / "cancel_requested", "true")

    signal.signal(signal.SIGTERM, request_cancel)
    signal.signal(signal.SIGINT, request_cancel)
    try:
        phases: tuple[Literal["generation", "validation"], ...] = (
            ("validation",)
            if state.phase == "validation"
            else ("generation", "validation")
        )
        for phase in phases:
            if (root / "cancel_requested").exists():
                state.status = RunStatus.CANCELLED
                break
            state.phase = phase
            save_state(root, state)
            nonce = str(uuid4())
            write_launch_intent(root / "phase-runtime.json", nonce)
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "ge_core.harbor_runtime",
                    "--runtime-state",
                    str(root / "phase-runtime.json"),
                    "--run-id",
                    nonce,
                    "--harbor-bin",
                    sys.executable,
                    "--",
                    "-m",
                    "ge_core.plugins.skill2env.local_runtime",
                    "--root",
                    str(root),
                    "--phase",
                    phase,
                ],
                start_new_session=True,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            )
            while child.poll() is None:
                if (root / "cancel_requested").exists() or time.monotonic() >= deadline:
                    signal_runtime(root / "phase-runtime.json", signal.SIGTERM)
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        signal_runtime(root / "phase-runtime.json", signal.SIGKILL)
                        child.wait(timeout=5)
                    state.status = (
                        RunStatus.CANCELLED
                        if (root / "cancel_requested").exists()
                        else RunStatus.FAILED
                    )
                    state.error = (
                        None
                        if state.status is RunStatus.CANCELLED
                        else "local conversion deadline exceeded"
                    )
                    break
                time.sleep(0.2)
            if state.status is not RunStatus.RUNNING:
                break
            if child.returncode:
                state.status = (
                    RunStatus.CANCELLED
                    if (root / "cancel_requested").exists()
                    else RunStatus.FAILED
                )
                state.error = (
                    None
                    if state.status is RunStatus.CANCELLED
                    else f"local {phase} phase failed"
                )
                break
            if phase == "generation":
                finish_creator_login(root)
        else:
            state.status = RunStatus.SUCCEEDED
    except Exception:
        state.status, state.error = RunStatus.FAILED, "local supervisor failed"
    finally:
        # Sandbox probes inherit the job label and mount only NOT_A_CREDENTIAL.
        # Labeled-container cleanup therefore covers probes without native login.
        if child is not None and child.poll() is None:
            signal_runtime(root / "phase-runtime.json", signal.SIGKILL)
            child.wait(timeout=5)
        asyncio.run(finalize_cleanup(root, state))


def main() -> None:
    """Run the trusted local supervisor or one credential-scoped phase."""
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--phase", choices=("generation", "validation"))
    args = parser.parse_args()
    if args.phase:
        asyncio.run(run_phase(args.root, args.phase))
    else:
        supervise(args.root)


if __name__ == "__main__":
    main()
