"""Execute a granted AWS phase through GE's existing Harbor phase runtime."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import boto3

from ge_core.adapters.s3_storage import S3Storage
from ge_core.aws_batch.image_staging import stage_registry_images
from ge_core.aws_batch.objects import S3NamedObjectStore
from ge_core.aws_batch.registry_credentials import (
    PullToken,
    phase_credentials,
    refresh_token,
)
from ge_core.gcp_batch.manifest import BatchPhase, CasLocation, SecretPayload
from ge_core.gcp_batch.objects import NamedObjectMissing
from ge_core.gcp_batch.runner import run_phase
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.runner import RunHandle, RunStatus


class PhaseObjects:
    def __init__(self, control: S3NamedObjectStore, output: S3NamedObjectStore) -> None:
        self.control, self.output = control, output

    async def read(self, name: str) -> bytes:
        return await self.control.read(name)

    async def read_prefix(self, name: str, max_bytes: int) -> bytes:
        return await self.control.read_prefix(name, max_bytes)

    async def write(self, name: str, data: bytes) -> None:
        await self.output.write(name, data)

    async def exists(self, name: str) -> bool:
        return await self.output.exists(name)

    def names(
        self, prefix: str, *, after: str = "", limit: int | None = None
    ) -> AsyncIterator[str]:
        return self.output.names(prefix, after=after, limit=limit)

    async def delete_prefix(self, prefix: str) -> int:
        raise PermissionError("runtime cannot delete execution evidence")


class PhaseStorage(S3Storage):
    async def materialise_dir(
        self,
        digest: str,
        target: Path,
        *,
        select: Callable[[LayerEntry], bool] | None = None,
    ) -> None:
        source = S3Storage(self.bucket, client=self.client, prefix="agent")
        await source.materialise_dir(digest, target, select=select)


async def wait_for_grant(
    control: S3NamedObjectStore, job_id: UUID, phase: BatchPhase, deadline: datetime
) -> dict:
    provider_job = os.environ.get("AWS_BATCH_JOB_ID")
    if not provider_job:
        raise RuntimeError("AWS Batch job identity is required")
    while datetime.now(UTC) < deadline:
        try:
            grant = json.loads(
                await control.read(f"jobs/{job_id}/{phase.value}/grant.json")
            )
        except NamedObjectMissing:
            await asyncio.sleep(1)
            continue
        if grant.get("aws_job_id") != provider_job:
            raise RuntimeError("this AWS job has no execution grant")
        if datetime.fromisoformat(grant["expires_at"]) <= datetime.now(UTC):
            raise RuntimeError("execution grant expired")
        return grant
    raise RuntimeError("startup deadline expired before execution grant")


async def execute(args) -> None:
    session = boto3.Session(region_name=args.region)
    s3 = session.client("s3")
    control = S3NamedObjectStore(args.bucket, client=s3, prefix="control")
    phase = BatchPhase(args.phase)
    grant = await wait_for_grant(control, args.job_id, phase, args.start_deadline)
    response = await asyncio.to_thread(
        session.client("secretsmanager").get_secret_value, SecretId=grant["secret_arn"]
    )
    try:
        secret = SecretPayload.model_validate_json(response["SecretString"])
    except ValueError:
        raise RuntimeError("phase secret is incompatible with the runtime") from None
    if phase is BatchPhase.AGENT and secret.judge_credential is not None:
        raise RuntimeError("judge credentials cannot enter the agent phase")
    if phase is BatchPhase.GRADER and secret.credential is not None:
        raise RuntimeError("agent credentials cannot enter the grader phase")
    credentials = phase_credentials(
        session, args.registry_audience, args.registry_puller
    )

    async def source_token() -> PullToken:
        return await asyncio.to_thread(refresh_token, credentials, request_timeout=10)

    def stage(images: dict[str, str]) -> None:
        stage_registry_images(
            images, credentials=credentials, repository=args.registry_repository
        )

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    def task_store(location: CasLocation) -> S3Storage:
        if location.bucket != args.bucket:
            raise ValueError("task inputs must be staged in this region")
        return S3Storage(location.bucket, client=s3, prefix="inputs")

    async def before_submit() -> None:
        if stop.is_set() or datetime.now(UTC) >= args.start_deadline:
            raise RuntimeError("startup deadline expired before Harbor launch")
        await wait_for_grant(control, args.job_id, phase, args.start_deadline)

    async def on_started(handle: RunHandle) -> None:
        if (
            handle.status is not RunStatus.RUNNING
            or datetime.now(UTC) >= args.start_deadline
        ):
            raise RuntimeError("Harbor did not start before the startup deadline")
        await S3NamedObjectStore(args.bucket, client=s3, prefix=phase.value).write(
            f"jobs/{args.job_id}/{phase.value}/started.json",
            json.dumps(
                {
                    "aws_job_id": os.environ["AWS_BATCH_JOB_ID"],
                    "started_at": datetime.now(UTC).isoformat(),
                }
            ).encode(),
        )

    await run_phase(
        job_id=args.job_id,
        phase=phase,
        named=PhaseObjects(
            control, S3NamedObjectStore(args.bucket, client=s3, prefix=phase.value)
        ),
        batch_cas=PhaseStorage(args.bucket, client=s3, prefix=phase.value),
        task_cas_for=task_store,
        work=Path("/ge-work") / str(args.job_id) / phase.value,
        secret=secret,
        runner_image=args.runner_image,
        stop=stop,
        stage=stage,
        source_build_token_source=source_token,
        before_submit=before_submit,
        on_started=on_started,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-id", type=UUID, required=True)
    parser.add_argument("--phase", choices=[p.value for p in BatchPhase], required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--runner-image", required=True)
    parser.add_argument("--registry-repository", required=True)
    parser.add_argument("--registry-audience", required=True)
    parser.add_argument("--registry-puller", required=True)
    parser.add_argument("--start-deadline", type=datetime.fromisoformat, required=True)
    asyncio.run(execute(parser.parse_args()))


if __name__ == "__main__":
    main()
