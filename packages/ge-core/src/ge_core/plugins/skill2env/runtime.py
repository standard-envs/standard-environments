"""Trusted in-VM adapter around NVIDIA's isolated creator and GE Harbor validator."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import shutil
import tarfile
from pathlib import Path
from uuid import UUID

from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.bundle import materialise_bundle
from ge_core.gcp_batch.egress import sidecar_local_name
from ge_core.gcp_batch.objects import GcsNamedObjectStore
from ge_core.harbor.reward_errors import collect_reward_errors
from ge_core.harbor.source_network import BuildNetwork, build_network_policy
from ge_core.plugins.skill2env.contracts import (
    MAX_AUTH_BYTES,
    MAX_CANDIDATE_BYTES,
    MAX_CANDIDATE_FILES,
    MAX_SOURCE_BYTES,
    MAX_SOURCE_FILES,
    MAX_VARIANTS,
    PROGRESS_STATUSES,
    VALIDATION_CPUS,
    VALIDATION_MEMORY_MB,
    GenerationInput,
    creator_memory_limit_mb,
    iter_regular_tree,
)
from ge_core.plugins.skill2env.gcp_runner import (
    MAX_GCP_AUTH_BYTES,
    SECRET_ENV,
    object_name,
)

MAX_HANDOFF_FILES = MAX_VARIANTS * (MAX_CANDIDATE_FILES + 1) + MAX_SOURCE_FILES + 2
MAX_HANDOFF_BYTES = MAX_VARIANTS * MAX_CANDIDATE_BYTES + MAX_SOURCE_BYTES + 64 * 1024

# Allow 8 KiB per entry for PAX metadata, headers and padding, plus 1% for gzip.
MAX_CANDIDATE_ARCHIVE_BYTES = (
    MAX_HANDOFF_BYTES + MAX_HANDOFF_FILES * 8192 + tarfile.RECORDSIZE
) * 101 // 100 + 64


def _check_archive_size(data: bytes) -> None:
    """Apply the shared compressed handoff cap before extraction or publication."""
    if len(data) > MAX_CANDIDATE_ARCHIVE_BYTES:
        raise ValueError("candidate archive is too large")


def archive_candidates(root: Path) -> bytes:
    """Export bounded regular files after authoring containers stop."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for path in iter_regular_tree(
            root, max_files=MAX_HANDOFF_FILES, max_bytes=MAX_HANDOFF_BYTES
        ):
            archive.add(
                path, arcname=path.relative_to(root).as_posix(), recursive=False
            )
    data = stream.getvalue()
    _check_archive_size(data)
    return data


def extract_candidates(data: bytes, root: Path) -> None:
    """Reject escaping links and archive bombs before validating a generated bundle."""
    _check_archive_size(data)
    count, expanded = 0, 0
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r|gz") as archive:
        for entry in archive:
            count += 1
            expanded += entry.size
            if count > MAX_HANDOFF_FILES or expanded > MAX_HANDOFF_BYTES:
                raise ValueError("candidate archive exceeds extraction limits")
            path = Path(entry.name)
            if (
                path.is_absolute()
                or ".." in path.parts
                or not (entry.isfile() or entry.isdir())
            ):
                raise ValueError("unsafe candidate archive entry")
            archive.extract(entry, root, filter="data")


def native_auth_rotation(original: str | None, auth: Path) -> bytes | None:
    """Return changed native login bytes only for the original account."""
    if original is None:
        return None
    try:
        if (
            auth.is_symlink()
            or not auth.is_file()
            or auth.stat().st_size > MAX_AUTH_BYTES
        ):
            return None
        rotated = auth.read_bytes()
        before, after = json.loads(original), json.loads(rotated)
        if (
            not isinstance(before, dict)
            or not isinstance(after, dict)
            or before == after
        ):
            return None
        for value in (before, after):
            tokens = value.get("tokens")
            if (
                value.get("auth_mode") not in (None, "chatgpt")
                or not isinstance(tokens, dict)
                or any(
                    not isinstance(tokens.get(key), str) or not tokens[key]
                    for key in ("account_id", "access_token", "refresh_token")
                )
            ):
                return None
        if before["tokens"]["account_id"] != after["tokens"]["account_id"]:
            return None
    except (OSError, ValueError, TypeError):
        return None
    return rotated


async def docker_command(*args: str, timeout: float = 120) -> str:
    """Execute trusted Docker setup with a credential-free process environment."""
    process = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
    try:
        stdout, _stderr = await asyncio.wait_for(process.communicate(), timeout)
    except BaseException:
        process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise RuntimeError("trusted Docker setup failed")
    return stdout.decode()


class SecuredHarborTrialRunner:
    """Run upstream Oracle/NOP acceptance with GE's isolated source builder."""

    def run(
        self, task_dir: Path, *, agent: str, jobs_dir: Path
    ) -> dict[str, float | int]:
        """Run Harbor with GE's isolated source builder."""
        from harbor.job import Job
        from harbor.models.job.config import (
            AgentConfig,
            DatasetConfig,
            EnvironmentConfig,
            JobConfig,
        )

        from ge_core.plugins.skill2env._upstream.buildaudit import BuildAuditError

        async def execute() -> dict[str, float | int]:
            """Run exactly one trial and refuse missing rewards or any exception."""
            config = JobConfig(
                job_name=agent,
                jobs_dir=jobs_dir,
                n_attempts=1,
                n_concurrent_trials=1,
                quiet=True,
                agents=[AgentConfig(name=agent)],
                datasets=[
                    DatasetConfig(path=task_dir.parent, task_names=[task_dir.name])
                ],
                environment=EnvironmentConfig(
                    type="docker",
                    force_build=True,
                    delete=True,
                    override_cpus=VALIDATION_CPUS,
                    override_memory_mb=VALIDATION_MEMORY_MB,
                    import_path="ge_core.harbor.source_environment:SourceDockerEnvironment",
                    kwargs={"source_build_state": str(jobs_dir / "build-state")},
                ),
            )
            job = await Job.create(config)
            result = await job.run()
            if len(result.trial_results) != 1:
                raise BuildAuditError("Harbor produced an unexpected trial count")
            trial = result.trial_results[0]
            if (
                trial.exception_info is not None
                or trial.verifier_result is None
                or trial.verifier_result.rewards is None
            ):
                raise BuildAuditError(
                    "Harbor trial failed or produced no verifier reward"
                )
            reward_errors = collect_reward_errors(job.job_dir / trial.trial_name)
            if reward_errors:
                raise BuildAuditError(
                    f"Harbor {agent} produced terminal reward errors: "
                    + ", ".join(sorted(reward_errors))
                )
            return trial.verifier_result.rewards

        return asyncio.run(execute())


async def read_auth_version(version: str) -> str:
    """Fetch native login inside the VM so Batch never expands it into logged argv."""
    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()
    try:
        response = await asyncio.to_thread(client.access_secret_version, name=version)
        return response.payload.data.decode("utf-8")
    finally:
        client.transport.close()


async def run_phase(job_id: UUID, phase: str) -> None:
    """Read a frozen request, run one isolated phase, and publish its bound receipt."""
    from ge_core.gcp_batch.runner import _docker_login_artifact_registry
    from ge_core.plugins.skill2env._upstream.buildaudit import BuildAuditor
    from ge_core.plugins.skill2env.creator_image import creator_image
    from ge_core.plugins.skill2env.engine import (
        generate_candidates,
        validate_candidates,
    )

    bucket, project = (
        os.environ["GE_SKILL2ENV_BUCKET"],
        os.environ["GE_SKILL2ENV_PROJECT"],
    )
    named = GcsNamedObjectStore(bucket, project=project)
    storage = GcsStorage(
        os.environ["GE_SKILL2ENV_CAS_BUCKET"],
        project=os.environ["GE_SKILL2ENV_CAS_PROJECT"],
    )
    work = Path("/work/skill2env") / str(job_id) / phase
    auth = work.parent / "credential" / "auth.json"
    secret = os.environ.pop(SECRET_ENV, None)
    original_auth = secret
    candidate_root = work / "candidates"
    network: BuildNetwork | None = None
    try:
        request = GenerationInput.model_validate_json(
            await named.read(object_name(job_id, "control", "request.json"))
        )
        if request.job_id != job_id:
            raise ValueError("Skill2Env request identity mismatch")
        policy = json.loads(os.environ["GE_SKILL2ENV_POLICY"])
        creator_network_policy = (
            build_network_policy(
                {
                    "mode": "allowlist" if policy["allowed_hosts"] else "none",
                    "allowed_hosts": policy["allowed_hosts"],
                }
            )
            if phase == "generation"
            else None
        )
        if phase == "generation":
            if not secret and (version := os.environ.get("GE_SKILL2ENV_AUTH_VERSION")):
                secret = await read_auth_version(version)
                original_auth = secret
            creator_memory_mb = creator_memory_limit_mb(
                policy["memory_mb"], policy["max_parallel_workers"]
            )
        work.mkdir(parents=True, mode=0o700, exist_ok=True)
        source = await materialise_bundle(
            storage, request.source.manifest_digest, work / "source-cache"
        )
        shutil.copytree(source, work / "source", dirs_exist_ok=True)
        if policy.get("registry_host"):
            await asyncio.to_thread(
                _docker_login_artifact_registry, policy["registry_host"]
            )
        sidecar = policy["egress_sidecar_image"]
        await docker_command("pull", sidecar, timeout=900)
        await docker_command("tag", sidecar, sidecar_local_name())
        if phase == "generation":
            if not secret:
                raise ValueError("conversion credential missing")
            auth.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            auth.write_text(secret)
            auth.chmod(0o600)
            secret = None
            network_root = work.parent / "network"
            network_root.mkdir(mode=0o700, exist_ok=True)
            assert creator_network_policy is not None
            network = BuildNetwork(
                "ge-s2e-" + job_id.hex,
                network_root,
                creator_network_policy,
            )
            await network.start(docker_command)
            # The review supplied no bypass of this isolated network policy.
            # These flags share its owner namespace and drop all capabilities;
            # local checks do not certify hosted execution or sandbox escapes.
            flags = [
                "--network",
                "container:" + network.owner,
                "--cap-drop",
                "ALL",
                "--pids-limit",
                "512",
                "--memory",
                str(creator_memory_mb) + "m",
                "--cpus",
                str(policy["cpus"] / policy["max_parallel_workers"]),
                "--security-opt",
                "no-new-privileges",
            ]
            for name, value in network.proxy_environment().items():
                flags.extend(["--env", name + "=" + value])
            loop = asyncio.get_running_loop()

            def progress(event: dict) -> None:
                """Persist safe candidate stages for the owner."""
                variant = event.get("variant")
                status = event.get("status")
                if (
                    type(variant) is not int
                    or not 0 <= variant < MAX_VARIANTS
                    or status not in PROGRESS_STATUSES
                ):
                    return
                data = json.dumps(
                    {"job_id": str(job_id), "variant": variant, "status": status}
                ).encode()
                future = asyncio.run_coroutine_threadsafe(
                    named.write(
                        object_name(job_id, phase, f"progress/{variant}.json"), data
                    ),
                    loop,
                )
                future.result(timeout=60)

            async with creator_image(
                work,
                policy.get("codex_image"),
                cpus=policy["cpus"],
                memory_mb=policy["memory_mb"],
                build_allowed_hosts=policy["build_allowed_hosts"],
            ) as image:
                candidate_root = await asyncio.to_thread(
                    generate_candidates,
                    request,
                    auth,
                    work,
                    progress,
                    container_args=tuple(flags),
                    generator_image=image,
                    max_parallel_workers=policy["max_parallel_workers"],
                )
            # No credential or rotated login state accompanies candidate handoff.
            await named.write(
                object_name(job_id, phase, "candidates.tar.gz"),
                archive_candidates(candidate_root),
            )
        elif phase == "validation":
            if secret:
                raise ValueError("validation VM received forbidden credential material")
            if request.revalidate_archive_digest is not None:
                candidate_root.mkdir(mode=0o700, parents=True, exist_ok=True)
                task = await materialise_bundle(
                    storage, request.revalidate_archive_digest, work / "task-cache"
                )
                # Validation follows inventory.path; its generated task name
                # does not choose the retained revalidation directory.
                shutil.copytree(task, candidate_root / "task")
                from harbor.models.task.config import TaskConfig

                config = TaskConfig.model_validate_toml(
                    (task / "task.toml").read_text()
                )
                task_name = str(config.task.name)
                inventory = {
                    "job_id": str(job_id),
                    "owner_id": request.owner_id,
                    "source_bundle_digest": request.source.bundle_digest,
                    "attempts": [
                        {
                            "variant": 0,
                            "task_name": task_name,
                            "status": "candidate",
                            "path": "task",
                        }
                    ],
                }
                (candidate_root / "inventory.json").write_text(json.dumps(inventory))
            else:
                data = await named.read_prefix(
                    object_name(job_id, "generation", "candidates.tar.gz"),
                    MAX_CANDIDATE_ARCHIVE_BYTES + 1,
                )
                _check_archive_size(data)
                extract_candidates(data, candidate_root)

            result = await validate_candidates(
                request,
                work,
                candidate_root,
                storage,
                auditor=BuildAuditor(trial_runner=SecuredHarborTrialRunner()),
                build_allowed_hosts=tuple(policy["build_allowed_hosts"]),
                run_trials=request.revalidate_task_id is not None,
            )
            await named.write(
                object_name(job_id, phase, "result.json"),
                result.model_dump_json().encode(),
            )
        else:
            raise ValueError("unsupported Skill2Env phase")
    finally:
        rotation = None
        try:
            rotation = (
                native_auth_rotation(original_auth, auth)
                if phase == "generation"
                else None
            )
        finally:
            try:
                try:
                    if auth.parent.exists():
                        shutil.rmtree(auth.parent)
                finally:
                    try:
                        if network:
                            await network.close(docker_command)
                    finally:
                        try:
                            await storage.close()
                        finally:
                            await named.close()
            finally:
                if rotation is not None:
                    if len(rotation) > MAX_GCP_AUTH_BYTES:
                        raise ValueError(
                            "Skill2Env rotation exceeds the 64 KiB provider limit"
                        )
                    from google.cloud import secretmanager

                    secret_client = secretmanager.SecretManagerServiceClient()
                    try:
                        original_version = os.environ["GE_SKILL2ENV_AUTH_VERSION"]
                        await asyncio.to_thread(
                            secret_client.add_secret_version,
                            parent=original_version.rsplit("/versions/", 1)[0],
                            payload=secretmanager.SecretPayload(data=rotation),
                        )
                    finally:
                        secret_client.transport.close()
    # A receipt is written only after resource cleanup completed successfully.
    named = GcsNamedObjectStore(bucket, project=project)
    try:
        await named.write(
            object_name(job_id, phase, "done.json"),
            json.dumps({"job_id": str(job_id), "phase": phase}).encode(),
        )
    finally:
        await named.close()


def main() -> None:
    """Expose the pinned Batch entrypoint without API or database access."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", type=UUID, required=True)
    parser.add_argument("--phase", choices=("generation", "validation"), required=True)
    args = parser.parse_args()
    asyncio.run(run_phase(args.job_id, args.phase))


if __name__ == "__main__":
    main()
