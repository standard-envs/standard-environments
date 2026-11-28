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
SYSBOX_VERSION = "0.7.1"
FUSE3_VERSION = "3.14.0-4"  # Debian 12 ships FUSE 2; sysbox-fs needs fusermount3
SYSBOX_DEB_SHA256 = "9d6d5484f980d0a17f86c492c1262015c2afb66280bdb97215b79fde6a0261c5"
SYSBOX_URL = (
    "https://github.com/nestybox/sysbox/releases/download/"
    f"v{SYSBOX_VERSION}/sysbox-ce_{SYSBOX_VERSION}.linux_amd64.deb"
)

# Before any pull (the package restarts dockerd). Any failed check stops the script
# before "ok": each unit checked alone; grep reads all of docker's output (pipefail).
SYSBOX_INSTALL = f"""export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq fuse3={FUSE3_VERSION} libfuse3-3={FUSE3_VERSION}
DEB=/root/sysbox-ce.deb
curl -fsSL -o "$DEB" {SYSBOX_URL}
echo "{SYSBOX_DEB_SHA256}  $DEB" | sha256sum -c -
apt-get install -y -qq "$DEB"
rm -f "$DEB"
command -v fusermount3
systemctl start sysbox-mgr sysbox-fs
systemctl is-active sysbox-mgr
systemctl is-active sysbox-fs
docker info --format '{{{{json .Runtimes}}}}' | grep '"sysbox-runc"' >/dev/null
"""

KERNEL_6_12_INSTALL = """export DEBIAN_FRONTEND=noninteractive
LINE='deb http://deb.debian.org/debian bookworm-backports main'
echo "$LINE" >/etc/apt/sources.list.d/backports.list
apt-get update -qq
PKGS="linux-image-cloud-amd64 linux-headers-cloud-amd64"
apt-get install -y -qq -t bookworm-backports $PKGS
apt-get install -y -qq gcc make dkms ca-certificates curl
update-grub
"""

PREAMBLE = """#!/bin/bash
set -euo pipefail
MD=http://metadata.google.internal/computeMetadata/v1
trap 'curl -sf -X PUT -H "Metadata-Flavor: Google" -d failed \
  "$MD/instance/guest-attributes/ge-bake/status" || true; shutdown -h now' ERR
%(sysbox)s"""

DOCKER_PULL = """HOST=%(host)s
TOKEN=$(curl -sf -H 'Metadata-Flavor: Google' \
  "$MD/instance/service-accounts/default/token" \
  | python3 -c 'import json,sys;print(json.load(sys.stdin)["access_token"])')
echo "$TOKEN" | docker login -u oauth2accesstoken --password-stdin "https://$HOST"
for ref in %(refs)s; do docker pull --quiet "$ref"; done
docker logout "https://$HOST" || true
rm -rf /root/.docker
docker image ls --digests
"""

EPILOGUE = """sync
curl -sf -X PUT -H 'Metadata-Flavor: Google' -d ok \
  "$MD/instance/guest-attributes/ge-bake/status"
shutdown -h now
"""

STARTUP = PREAMBLE + DOCKER_PULL + EPILOGUE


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
    p.add_argument("--disk-gb", type=int, default=50)
    p.add_argument("--machine-type", default="e2-standard-4")
    p.add_argument("--keep-vm", action="store_true")
    p.add_argument(
        "--sysbox",
        action="store_true",
        help=f"also install the Sysbox runtime {SYSBOX_VERSION} (runtime: sysbox-runc)",
    )
    p.add_argument(
        "--kernel-6-12",
        action="store_true",
        help="install bookworm-backports 6.12 kernel, headers, and gcc/make/dkms",
    )
    p.add_argument("refs", nargs="*", help="registry refs, digest-pinned")
    a = p.parse_args()
    if not a.refs and not a.kernel_6_12:
        p.error("refs required unless --kernel-6-12 is set")
    bad = [r for r in a.refs if "@sha256:" not in r]
    if bad:
        sys.exit(f"refs must be digest-pinned: {bad}")

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    vm = f"ge-bake-{stamp}"
    image = f"{a.family}-{stamp}"
    extras = (KERNEL_6_12_INSTALL if a.kernel_6_12 else "") + (
        SYSBOX_INSTALL if a.sysbox else ""
    )
    pull = (
        DOCKER_PULL % {"host": a.registry_host, "refs": " ".join(a.refs)}
        if a.refs
        else ""
    )
    script = (PREAMBLE % {"sysbox": extras}) + pull + EPILOGUE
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
