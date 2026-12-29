"""Operator-only Batch VMX compatibility probe and separate artifact grader."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from google.api_core.exceptions import GoogleAPICallError
from google.auth.credentials import AnonymousCredentials
from google.cloud import batch_v1

from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.file_digest import sha256_file
from ge_core.gcp_batch.client import (
    SUCCEEDED,
    BatchJobExists,
    BatchJobMissing,
    BatchJobRequest,
    BatchJobView,
    GoogleBatchClient,
)
from ge_core.gcp_batch.shape import _FAMILIES
from ge_core.harbor.source_approval import image_digest
from ge_core.layer_manifest import digest_bytes

N2_MACHINES = {
    f"n2-{kind}-{cpus}"
    for kind in ("standard", "highcpu", "highmem")
    for cpus in _FAMILIES["n2"][0]
}
VMX = "projects/vm-options/global/licenses/enable-vmx"
KVM = Path("/dev/kvm")
BASE = Path("/opt/pilot/root.raw")


def parse(argv: list[str]) -> argparse.Namespace:
    """Print an offline job by default. Submission always requires --submit."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for field in (
        "project",
        "region",
        "service-account",
        "network",
        "subnetwork",
        "cas",
        "boot-image",
        "runner",
        "base-sha256",
    ):
        parser.add_argument("--" + field, required=True)
    parser.add_argument(
        "--deadline", required=True, type=int, help="Batch task seconds"
    )
    parser.add_argument("--machine", default="n2-standard-4")
    parser.add_argument("--grade", type=UUID, metavar="TRIAL")
    parser.add_argument("--submit", action="store_true")
    return parser.parse_args(argv)


def request(args: argparse.Namespace, trial: UUID, grade: bool) -> BatchJobRequest:
    """Select one fresh VM and give the trusted probe alone the KVM device."""
    if args.machine not in N2_MACHINES:
        raise ValueError("use a predefined Intel N2 CPU shape")
    if not re.fullmatch("[a-z][a-z0-9-]*", args.boot_image):
        raise ValueError("supply a custom boot image name in the job project")
    if not re.fullmatch("[0-9a-f]{64}", args.base_sha256):
        raise ValueError("supply the raw base disk SHA-256 in lowercase hex")
    if args.deadline <= 0 or not all(
        (args.service_account, args.network, args.subnetwork, args.cas)
    ):
        raise ValueError(
            "provide a positive deadline, account, network, subnet and CAS"
        )
    image_digest(args.runner)
    stage = "grade" if grade else "probe"
    env = {
        "PILOT_STAGE": stage,
        "PILOT_TRIAL": trial.hex,
        "PILOT_CAS": args.cas,
        "PILOT_PROJECT": args.project,
    }
    if not grade:
        env["PILOT_BASE"] = args.base_sha256
    return BatchJobRequest(
        job_id=f"vmx-{stage}-{trial.hex}",
        image=args.runner,
        entrypoint="python",
        args=("-m", "ge_core.gcp_batch.nested_vm_pilot", "run-phase"),
        container_options="--network host" + ("" if grade else " --device=/dev/kvm"),
        container_volumes=(),
        plain_env=env,
        secret_env={},
        # Batch receives a name. Only trusted publishers may
        # control it because the license check cannot pin the image ID.
        boot_image=f"projects/{args.project}/global/images/{args.boot_image}",
        boot_disk_gb=50,
        provisioning_model="STANDARD",
        service_account=args.service_account,
        machine_type=args.machine,
        max_run_seconds=args.deadline,
        labels={"vmx-pilot": trial.hex},
        region=args.region,
        network=args.network,
        subnetwork=args.subnetwork,
        external_ip=False,
    )


async def submit(
    args: argparse.Namespace,
    trial: UUID,
    grade: bool,
    client: GoogleBatchClient,
    images: Any,
) -> BatchJobView:
    """Check the named image and inspect a grader's predecessor once."""
    job = request(args, trial, grade)
    image = await asyncio.to_thread(
        images.get, project=args.project, image=args.boot_image
    )
    if not any(item == VMX or item.endswith("/" + VMX) for item in image.licenses):
        raise ValueError(f"{job.boot_image} lacks {VMX}")
    if grade:
        probe = request(args, trial, False)
        parent = f"projects/{args.project}/locations/{args.region}"
        previous = await client.get_job(f"{parent}/jobs/{probe.job_id}")
        if previous.state != SUCCEEDED:
            raise RuntimeError(
                f"Probe {previous.state}: {previous.last_description()}. "
                "Check Batch logs for VMX and /dev/kvm availability."
            )
    try:
        return await client.create_job(job)
    except GoogleAPICallError as exc:
        raise RuntimeError(
            f"Batch rejected {job.job_id} on {job.boot_image}: {exc}"
        ) from exc


def boot(trial: UUID, pin: str) -> bytes:
    """Boot a private copy of the synthetic guest as an unprivileged KVM user."""
    from tempfile import TemporaryDirectory

    if not KVM.is_char_device():
        raise RuntimeError(
            "missing /dev/kvm on N2, verify enable-vmx and device mapping"
        )
    if BASE.stat().st_mode & 0o222 or sha256_file(BASE)[0] != pin:
        raise ValueError("expected the pinned read-only raw base disk")
    uid = 65534
    group = KVM.stat().st_gid
    with TemporaryDirectory() as directory:
        os.chown(directory, uid, group)
        overlay = f"{directory}/trial.qcow2"

        def run(command: list[str]) -> bytes:
            """Drop root, supplementary groups and inherited environment."""
            return subprocess.run(
                command,
                user=uid,
                group=group,
                extra_groups=[],
                env={},
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
            ).stdout

        run(
            ["qemu-img", "create", "-f", "qcow2", "-F", "raw", "-b", str(BASE), overlay]
        )
        return run(
            [
                "qemu-system-x86_64",
                "-accel",
                "kvm",
                "-cpu",
                "host",
                "-m",
                "512",
                "-nodefaults",
                "-no-reboot",
                "-nic",
                "none",
                "-display",
                "none",
                "-monitor",
                "none",
                "-serial",
                "stdio",
                "-drive",
                f"file={overlay},if=virtio,format=qcow2",
                "-kernel",
                "/opt/pilot/vmlinuz",
                "-append",
                f"console=ttyS0 root=/dev/vda rw panic=1 init=/init -- {trial.hex}",
            ]
        )


async def phase(
    store: GcsStorage | LocalFileStorage,
    trial: UUID,
    stage: str,
    pin: str,
) -> str:
    """Export one serial record from the guest or verify it on the grader VM."""
    proof = f"isolation.txt {trial.hex} loopback-only overlay-ok".encode()
    digest = digest_bytes(proof)
    if stage == "probe":
        console = boot(trial, pin)
        if proof not in console.splitlines():
            raise RuntimeError("guest did not confirm isolation and overlay writes")
        await store.put_bytes(proof, content_type="text/plain")
    elif stage != "grade" or await store.get_prefix(digest, len(proof) + 1) != proof:
        raise RuntimeError("invalid pilot artifact or stage")
    return digest


async def run_phase() -> None:
    """Use the VM's identity for CAS outside the guest."""
    env = os.environ
    store = GcsStorage(env["PILOT_CAS"], project=env["PILOT_PROJECT"])
    try:
        print(
            await phase(
                store,
                UUID(env["PILOT_TRIAL"]),
                env["PILOT_STAGE"],
                env.get("PILOT_BASE", ""),
            )
        )
    finally:
        await store.close()


async def operator(args: argparse.Namespace) -> None:
    """Render a wire job offline or submit exactly one stage with local ADC."""
    trial = args.grade or uuid4()
    grade = args.grade is not None
    client = GoogleBatchClient(
        project=args.project,
        region=args.region,
        credentials=None if args.submit else AnonymousCredentials(),
    )
    try:
        if not args.submit:
            job = client._build(request(args, trial, grade))
            print(f"Offline. Image license unverified: {VMX}", file=sys.stderr)
            print(batch_v1.Job.to_json(job))
            return
        from google.cloud.compute_v1 import ImagesClient

        with ImagesClient() as images:
            view = await submit(args, trial, grade, client, images)
        print(f"{view.name} {view.state} trial={trial.hex}")
    finally:
        await client.close()


if __name__ == "__main__":
    try:
        asyncio.run(
            run_phase()
            if sys.argv[1:] == ["run-phase"]
            else operator(parse(sys.argv[1:]))
        )
    except (
        BatchJobExists,
        BatchJobMissing,
        GoogleAPICallError,
        OSError,
        RuntimeError,
        ValueError,
        subprocess.CalledProcessError,
    ) as error:
        raise SystemExit(f"VMX pilot: {error}") from error
