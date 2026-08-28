"""Bake a GCE boot image whose Docker cache already holds the platform images.

Batch gives every phase a fresh VM, so without this each phase re-pulls every
task image from Artifact Registry (apex env: 5.57 GB, ~5.5 min). Repeatable:
boot batch-debian in the private subnet, pull by digest, snapshot to an image
family the instance template selects. Rerun after every `push_task_image.py`.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime

SOURCE_IMAGE_FAMILY = "batch-debian-12-official"
SOURCE_IMAGE_PROJECT = "batch-custom-image"

STARTUP = """#!/bin/bash
set -euo pipefail
HOST=%(host)s
MD=http://metadata.google.internal/computeMetadata/v1
TOKEN=$(curl -sf -H 'Metadata-Flavor: Google' \
  "$MD/instance/service-accounts/default/token" \
  | python3 -c 'import json,sys;print(json.load(sys.stdin)["access_token"])')
echo "$TOKEN" | docker login -u oauth2accesstoken --password-stdin "https://$HOST"
for ref in %(refs)s; do docker pull --quiet "$ref"; done
docker logout "https://$HOST" || true
rm -rf /root/.docker
docker image ls --digests
sync
curl -sf -X PUT -H 'Metadata-Flavor: Google' -d ok \
  "$MD/instance/guest-attributes/ge-bake/status"
shutdown -h now
"""


def run(args: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=True, text=True, capture_output=True, **kw)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--project", required=True)
    p.add_argument("--zone", required=True)
    p.add_argument("--subnetwork", required=True, help="subnet name or self link")
    p.add_argument("--service-account", required=True, help="runner SA email")
    p.add_argument("--registry-host", default="us-east1-docker.pkg.dev")
    p.add_argument("--family", required=True, help="ge-batch-<dataset>")
    p.add_argument("--disk-gb", type=int, default=100)
    p.add_argument("--machine-type", default="e2-standard-4")
    p.add_argument("--keep-vm", action="store_true")
    p.add_argument("refs", nargs="+", help="registry refs, digest-pinned")
    a = p.parse_args()
    bad = [r for r in a.refs if "@sha256:" not in r]
    if bad:
        sys.exit(f"refs must be digest-pinned: {bad}")

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    vm = f"ge-bake-{stamp}"
    image = f"{a.family}-{stamp}"
    script = STARTUP % {"host": a.registry_host, "refs": " ".join(a.refs)}
    g = ["gcloud", "--project", a.project, "--quiet"]
    print(f"creating bake VM {vm}", flush=True)
    run(
        g
        + [
            "compute",
            "instances",
            "create",
            vm,
            f"--zone={a.zone}",
            f"--machine-type={a.machine_type}",
            f"--subnet={a.subnetwork}",
            "--no-address",
            f"--service-account={a.service_account}",
            "--scopes=cloud-platform",
            f"--image-family={SOURCE_IMAGE_FAMILY}",
            f"--image-project={SOURCE_IMAGE_PROJECT}",
            f"--boot-disk-size={a.disk_gb}GB",
            "--boot-disk-type=pd-balanced",
            "--shielded-secure-boot",
            "--shielded-vtpm",
            "--shielded-integrity-monitoring",
            "--labels=ge-managed=true,ge-role=bake",
            "--metadata=enable-guest-attributes=TRUE",
            "--metadata-from-file=startup-script=/dev/stdin",
        ],
        input=script,
    )
    deadline = time.time() + 3600
    while True:
        out = run(
            g
            + [
                "compute",
                "instances",
                "describe",
                vm,
                f"--zone={a.zone}",
                "--format=json",
            ]
        ).stdout
        state = json.loads(out)["status"]
        print(f"  {vm}: {state}", flush=True)
        if state == "TERMINATED":
            break
        if time.time() > deadline:
            sys.exit("bake VM did not shut down within an hour; inspect serial log")
        time.sleep(20)
    status = subprocess.run(
        g
        + [
            "compute",
            "instances",
            "get-guest-attributes",
            vm,
            f"--zone={a.zone}",
            "--query-path=ge-bake/status",
            "--format=value(value)",
        ],
        text=True,
        capture_output=True,
    ).stdout.strip()
    if status != "ok":
        sys.exit(f"startup script did not report ok (got {status!r}); VM {vm} kept")
    print(f"creating image {image} (family {a.family})", flush=True)
    run(
        g
        + [
            "compute",
            "images",
            "create",
            image,
            f"--source-disk={vm}",
            f"--source-disk-zone={a.zone}",
            f"--family={a.family}",
            "--labels=ge-managed=true",
            "--storage-location=" + a.zone.rsplit("-", 1)[0],
        ]
    )
    if not a.keep_vm:
        run(g + ["compute", "instances", "delete", vm, f"--zone={a.zone}"])
    print(f"boot image: projects/{a.project}/global/images/{image}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
