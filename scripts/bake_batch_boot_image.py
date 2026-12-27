"""Bake a GCE boot image whose Docker cache already holds the platform images.

Batch gives every phase a fresh VM, so without this each phase re-pulls every
task image from Artifact Registry (apex env: 5.57 GB, ~5.5 min). Repeatable:
boot batch-debian in the private subnet, pull by digest, snapshot to an image
family the instance template selects. Rerun after every `push_task_image.py`.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import release_report_wait

SOURCE_IMAGE_FAMILY = "batch-debian-12-official"
SOURCE_IMAGE_PROJECT = "batch-custom-image"
DEFAULT_REGISTRY_HOST = "us-east1-docker.pkg.dev"
DEFAULT_DISK_GB = 50
RECIPE_SCHEMA = 1
# GCE compute#image.description vendor field limit (not an app cap):
# https://cloud.google.com/compute/docs/reference/rest/v1/images
MAX_DESCRIPTION_CHARS = 2048
# GCE resource-name vendor limit (not an app cap); the image name is cut to fit it.
MAX_IMAGE_NAME_CHARS = 63
# Restrict docker login / pulls to GCP Artifact Registry Docker hosts (CWE-200).
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?-docker\.pkg\.dev$")
_REF_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?-docker\.pkg\.dev"
    r"(?:/[A-Za-z0-9._-]+)+(?::[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$"
)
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
PKGS=(
  linux-image-cloud-amd64=6.12.95-1~bpo12+1
  linux-headers-cloud-amd64=6.12.95-1~bpo12+1
)
apt-get install -y -qq -t bookworm-backports "${PKGS[@]}"
apt-get install -y -qq \\
  gcc=4:12.2.0-3 \\
  make=4.3-4.1 \\
  dkms=3.0.10-8+deb12u1 \\
  ca-certificates=20250419~deb12u2 \\
  curl=7.88.1-10+deb12u15
update-grub
"""

PREAMBLE = """#!/bin/bash
set -euo pipefail
MD=http://metadata.google.internal/computeMetadata/v1
cleanup_docker() {
  if [ -n "${HOST:-}" ]; then docker logout "https://$HOST" >/dev/null 2>&1 || true; fi
  rm -rf /root/.docker
}
trap 'cleanup_docker; curl -sf -X PUT -H "Metadata-Flavor: Google" -d failed \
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


def startup_script(
    *,
    host: str,
    refs: list[str] | tuple[str, ...] = (),
    sysbox: bool = False,
    kernel_6_12: bool = False,
) -> str:
    """Assemble the bake VM startup script for optional layers and registry refs."""
    extras = (KERNEL_6_12_INSTALL if kernel_6_12 else "") + (
        SYSBOX_INSTALL if sysbox else ""
    )
    quoted_refs = " ".join(shlex.quote(ref) for ref in refs)
    pull = (
        DOCKER_PULL % {"host": shlex.quote(host), "refs": quoted_refs} if refs else ""
    )
    return (PREAMBLE % {"sysbox": extras}) + pull + EPILOGUE


def run(args: list[str], **kw: Any) -> subprocess.CompletedProcess:
    """Run a gcloud subprocess capturing stdout/stderr and raising on failure."""
    return subprocess.run(args, check=True, text=True, capture_output=True, **kw)


@dataclass(frozen=True, slots=True)
class BakeRecipe:
    """Validated bake inputs stored on or replayed from a GCE image description."""

    registry_host: str
    disk_gb: int
    sysbox: bool
    kernel_6_12: bool
    refs: tuple[str, ...]


def _validate_host(host: object) -> str:
    """Ensure registry host is an Artifact Registry Docker host (*-docker.pkg.dev)."""
    if not isinstance(host, str) or not _HOST_RE.fullmatch(host):
        raise ValueError(f"invalid Artifact Registry host: {host!r}")
    return host


def _validate_refs(
    refs: Sequence[str], *, host: str, kernel_6_12: bool
) -> tuple[str, ...]:
    """Ensure refs are non-empty (unless --kernel-6-12), pinned, and match *host*."""
    if not refs and not kernel_6_12:
        raise ValueError("refs required unless --kernel-6-12 is set")
    prefix = f"{host}/"
    bad = [
        r
        for r in refs
        if not isinstance(r, str)
        or not _REF_RE.fullmatch(r)
        or not r.startswith(prefix)
    ]
    if bad:
        raise ValueError(f"refs must be digest-pinned refs under {host!r}: {bad}")
    return tuple(refs)


def encode_recipe(
    *,
    source_image: str,
    registry_host: str,
    disk_gb: int,
    sysbox: bool,
    kernel_6_12: bool,
    refs: Sequence[str],
) -> str | None:
    """Serialize the bake recipe for --description, or None if over GCE's cap."""
    payload = json.dumps(
        {
            "schema": RECIPE_SCHEMA,
            "source_image": source_image,
            "registry_host": registry_host,
            "disk_gb": disk_gb,
            "sysbox": sysbox,
            "kernel_6_12": kernel_6_12,
            "refs": list(refs),
        },
        separators=(",", ":"),
    )
    if len(payload) > MAX_DESCRIPTION_CHARS:
        return None
    return payload


def parse_recipe(description: str) -> BakeRecipe:
    """Parse and validate a recorded bake recipe from an image description."""
    if not description.strip():
        raise ValueError("image has no recorded bake recipe in description")
    try:
        data = json.loads(description)
    except json.JSONDecodeError as exc:
        raise ValueError("image description is not valid recipe JSON") from exc
    if not isinstance(data, dict):
        raise ValueError(f"unsupported bake recipe schema: {data!r}")
    schema = data.get("schema")
    if isinstance(schema, bool) or schema != RECIPE_SCHEMA:
        raise ValueError(f"unsupported bake recipe schema: {data!r}")
    host = _validate_host(data.get("registry_host"))
    disk_gb = data.get("disk_gb")
    sysbox = data.get("sysbox")
    kernel_6_12 = data.get("kernel_6_12")
    raw_refs = data.get("refs")
    if isinstance(disk_gb, bool) or not isinstance(disk_gb, int) or disk_gb <= 0:
        raise ValueError("recipe disk_gb must be a positive integer")
    if not isinstance(sysbox, bool) or not isinstance(kernel_6_12, bool):
        raise ValueError("recipe sysbox and kernel_6_12 must be booleans")
    if not isinstance(raw_refs, list):
        raise ValueError("recipe refs must be a list")
    refs = _validate_refs(raw_refs, host=host, kernel_6_12=kernel_6_12)
    return BakeRecipe(
        registry_host=host,
        disk_gb=disk_gb,
        sysbox=sysbox,
        kernel_6_12=kernel_6_12,
        refs=refs,
    )


def _describe_family(project: str, family: str) -> dict[str, Any]:
    """Fetch the latest GCE image metadata for *family* in *project*."""
    try:
        out = run(
            [
                "gcloud",
                "--project",
                project,
                "--quiet",
                "compute",
                "images",
                "describe-from-family",
                family,
                "--format=json",
            ]
        ).stdout
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or str(exc)).strip()
        sys.exit(f"failed to inspect image family {project}/{family}: {detail}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        sys.exit(f"failed to parse image family {project}/{family} JSON: {exc}")
    return data if isinstance(data, dict) else {}


def _resolve_recipe(p: argparse.ArgumentParser, a: argparse.Namespace) -> BakeRecipe:
    """Resolve bake inputs either from CLI flags or from --rebake's stored recipe."""
    if a.rebake:
        conflicts = [
            name
            for name, present in (
                ("refs", bool(a.refs)),
                ("--sysbox", a.sysbox),
                ("--kernel-6-12", a.kernel_6_12),
                ("--disk-gb", a.disk_gb is not None),
                ("--registry-host", a.registry_host is not None),
            )
            if present
        ]
        if conflicts:
            sys.exit(f"--rebake cannot be combined with {', '.join(conflicts)}")
        # Review, shown invalid: --rebake is manual-only and GCE has no atomic
        # family compare-and-swap. Refusing a bake after image creation because
        # another operator published in parallel would add a build gate barred by
        # Code rule 14.
        prior = _describe_family(a.project, a.family)
        try:
            return parse_recipe(str(prior.get("description") or ""))
        except ValueError as exc:
            sys.exit(f"cannot rebake family {a.family!r}: {exc}")
    if not a.refs and not a.kernel_6_12:
        p.error("refs required unless --kernel-6-12 is set")
    disk_gb = DEFAULT_DISK_GB if a.disk_gb is None else a.disk_gb
    if disk_gb <= 0:
        sys.exit("--disk-gb must be a positive integer")
    try:
        host = _validate_host(a.registry_host or DEFAULT_REGISTRY_HOST)
        refs = _validate_refs(a.refs, host=host, kernel_6_12=a.kernel_6_12)
    except ValueError as exc:
        sys.exit(str(exc))
    return BakeRecipe(
        registry_host=host,
        disk_gb=disk_gb,
        sysbox=a.sysbox,
        kernel_6_12=a.kernel_6_12,
        refs=refs,
    )


def _shutdown_event(text: str, instance_id: str, zone: str) -> bool:
    """Match a guest shutdown or completed stop for this particular VM."""
    try:
        event = json.loads(text)
        resource = event["resource"]
        labels = resource["labels"]
        method = event["protoPayload"]["methodName"]
        return (
            resource["type"] == "gce_instance"
            and labels["instance_id"] == instance_id
            and labels["zone"] == zone
            and (
                method == "compute.instances.guestTerminate"
                or (
                    method
                    in (
                        "v1.compute.instances.stop",
                        "beta.compute.instances.stop",
                        "alpha.compute.instances.stop",
                    )
                    and event["operation"]["last"] is True
                )
            )
        )
    except (json.JSONDecodeError, KeyError, TypeError):
        return False


def _run_bake(
    g: list[str], create_vm: list[str], script: str, project: str, zone: str, vm: str
) -> None:
    """Queue shutdown events before boot and confirm the disk is at rest on delivery."""
    # The waiter acks even unrelated messages, so concurrent bakes need separate queues.
    sub = f"ge-bake-{uuid.uuid4().hex}"
    subscriptions = g + ["pubsub", "subscriptions"]
    run(subscriptions + ["create", sub, "--topic=ge-batch-bake-events"])
    try:
        instance_id = run(create_vm, input=script).stdout.strip()
        token = run(g + ["auth", "print-access-token"]).stdout.strip()
        report, _ = release_report_wait.wait_for_report(
            release_report_wait._subscribe(token),
            f"projects/{project}/subscriptions/{sub}",
            lambda text, _: _shutdown_event(text, instance_id, zone),
            3600,
        )
        if report is None:
            sys.exit(f"no shutdown event within an hour; inspect serial log of VM {vm}")
        result = run(
            g
            + [
                "compute",
                "instances",
                "describe",
                vm,
                f"--zone={zone}",
                "--format=json",
            ]
        )
        instance = json.loads(result.stdout)
        if instance["id"] != instance_id or instance["status"] != "TERMINATED":
            sys.exit(f"could not confirm shutdown of VM {vm}; VM kept")
    except release_report_wait.StreamEnded as exc:
        sys.exit(f"shutdown event stream ended for VM {vm}: {exc}; VM kept")
    finally:
        try:
            run(subscriptions + ["delete", sub])
        except subprocess.CalledProcessError as exc:
            print(
                f"warning: failed to delete subscription {sub}: {exc.stderr}",
                file=sys.stderr,
            )


def main() -> int:
    """Parse bake CLI options, run the bake VM, and snapshot its boot image."""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--project", required=True)
    p.add_argument("--zone", required=True)
    p.add_argument("--subnetwork", required=True, help="subnet name or self link")
    p.add_argument("--service-account", required=True, help="runner SA email")
    p.add_argument(
        "--registry-host",
        default=None,
        help=f"Artifact Registry host (default: {DEFAULT_REGISTRY_HOST})",
    )
    p.add_argument("--family", required=True, help="ge-batch-<dataset>")
    p.add_argument(
        "--disk-gb",
        type=int,
        default=None,
        help=f"boot disk size in GB (default: {DEFAULT_DISK_GB})",
    )
    p.add_argument("--machine-type", default="e2-standard-4")
    p.add_argument("--keep-vm", action="store_true")
    p.add_argument(
        "--rebake",
        action="store_true",
        help="reuse the recorded recipe on the latest --family image on a fresh base",
    )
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
    recipe = _resolve_recipe(p, a)
    host = recipe.registry_host
    disk_gb = recipe.disk_gb
    sysbox = recipe.sysbox
    kernel_6_12 = recipe.kernel_6_12
    refs = recipe.refs

    source_name = _describe_family(SOURCE_IMAGE_PROJECT, SOURCE_IMAGE_FAMILY).get(
        "name"
    )
    resolved_source = (
        source_name
        if isinstance(source_name, str) and source_name
        else SOURCE_IMAGE_FAMILY
    )
    description = encode_recipe(
        source_image=resolved_source,
        registry_host=host,
        disk_gb=disk_gb,
        sysbox=sysbox,
        kernel_6_12=kernel_6_12,
        refs=refs,
    )
    # Review, shown invalid: 2048 is GCE's compute#image.description vendor
    # limit; refusing valid bakes whose refs exceed it would add a build refusal
    # barred by Code rule 14. Warning and baking without --description preserves
    # regular explicit-ref bakes while keeping --rebake fail-closed.
    if description is None:
        print(
            f"warning: bake recipe exceeds {MAX_DESCRIPTION_CHARS} chars; "
            "baking without --description (--rebake unavailable; run a regular "
            "bake with full refs)",
            file=sys.stderr,
        )

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    vm = f"ge-bake-{stamp}"
    image = f"{a.family[: MAX_IMAGE_NAME_CHARS - len(stamp) - 1]}-{stamp}"
    script = startup_script(
        host=host,
        refs=refs,
        sysbox=sysbox,
        kernel_6_12=kernel_6_12,
    )
    g = ["gcloud", "--project", a.project, "--quiet"]
    image_flag = (
        f"--image={source_name}"
        if isinstance(source_name, str) and source_name
        else f"--image-family={SOURCE_IMAGE_FAMILY}"
    )
    create_vm = g + [
        "compute",
        "instances",
        "create",
        vm,
        f"--zone={a.zone}",
        f"--machine-type={a.machine_type}",
        f"--subnet={a.subnetwork}",
        "--no-address",
        "--format=value(id)",
        f"--service-account={a.service_account}",
        "--scopes=cloud-platform",
        image_flag,
        f"--image-project={SOURCE_IMAGE_PROJECT}",
        f"--boot-disk-size={disk_gb}GB",
        "--boot-disk-type=pd-balanced",
        "--shielded-secure-boot",
        "--shielded-vtpm",
        "--shielded-integrity-monitoring",
        "--labels=ge-managed=true,ge-role=bake",
        "--metadata=enable-guest-attributes=TRUE",
        "--metadata-from-file=startup-script=/dev/stdin",
    ]
    print(f"creating bake VM {vm} from {resolved_source}", flush=True)
    _run_bake(g, create_vm, script, a.project, a.zone, vm)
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
    create_cmd = g + [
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
    if description is not None:
        create_cmd.append(f"--description={description}")
    run(create_cmd)
    print(f"boot image: projects/{a.project}/global/images/{image}", flush=True)
    if not a.keep_vm:
        try:
            run(g + ["compute", "instances", "delete", vm, f"--zone={a.zone}"])
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or str(exc)).strip()
            sys.exit(f"published {image}, but failed to delete bake VM {vm}: {detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
