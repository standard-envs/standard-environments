---
type: adr
title: "ADR-0118: Test nested KVM on Intel N2 with GCP Batch"
description: "Use a synthetic guest and a separate grader to check whether a licensed Batch boot image exposes KVM for OSWorld."
resource: "packages/ge-core/src/ge_core/gcp_batch/nested_vm_pilot.py"
tags: [adr, gcp-batch, isolation, osworld]
timestamp: "2026-12-29T00:00:00Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/gcp_batch/nested_vm_pilot.py"
  - "packages/ge-core/tests/test_nested_vm_pilot.py"
  - "scripts/nested-vm-init.sh"
related:
  - "okf/architectures/lane-contract.md"
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
links:
  - "https://linear.app/standard-environments/issue/STA-963"
---

# ADR-0118: Test nested KVM on Intel N2 with GCP Batch

## Decision

Before attempting OSWorld desktop tasks, test whether a custom Batch boot image
with the Compute `projects/vm-options/global/licenses/enable-vmx` license
exposes usable KVM on Intel N2. Keep this operator experiment outside the
scheduler and leave task Compose permissions unchanged.

Use two Batch jobs with a private subnet, no external IP and no host volumes.
The trusted runner uses host networking for Google APIs. Give the probe
container the KVM device. Run QEMU as UID 65534 with the device’s group,
including GID 0, and no supplementary groups. Use no guest NIC, a fresh
qcow2 overlay and a pinned, read-only raw backing file. Use a synthetic guest
under operator control. Treat its serial output as a compatibility check.
Keep untrusted code out of this experiment.

## Operator procedure

Use a project where only publishers trusted with the VM service account can
create or replace the selected boot image. Batch accepts a named image URL
without a separate immutable image ID. The license check cannot prevent a
publisher from replacing the image before Batch provisions either VM.

Prepare a Batch-compatible boot image in the job project and a digest-pinned
runner containing Python, this ge-core build, qemu-img and qemu-system-x86_64.
The runner starts as root to change ownership and drop privileges. Supply
`/opt/pilot/vmlinuz` with built-in virtio block, root filesystem and serial
console support and a populated `/dev` at boot. Package `/opt/pilot/root.raw`
with no write bits, a static
`/bin/busybox` with shell, mount, ip, cat and poweroff, a `/sys` mount point
and [the guest script](../../scripts/nested-vm-init.sh) installed as executable
`/init`. Make both files readable by the QEMU user.

Preview the probe with `uv run python -m ge_core.gcp_batch.nested_vm_pilot`.
Supply `--project`, `--region`, `--service-account`, `--network`, `--subnetwork`,
`--cas` (shared CAS bucket), `--boot-image` (image name), `--runner` (registry
reference by digest), `--base-sha256` (lowercase raw disk hash) and
`--deadline` (positive task seconds). The default `--machine` is
`n2-standard-4`. Choose a standard, highcpu or highmem N2 shape with a vCPU
count from the Batch sizing registry. The offline preview prints the job without checking
the license or the probe state.

For an authorized live test, use an account that can inspect the image,
create and read Batch jobs and act as the VM identity. Give that identity
Batch reporting, logging, image pull and CAS list/read access, plus CAS
create access under `sha256/` for the probe. Provide private access to Google
APIs. Add `--submit` to check the license and submit one job. Save the printed
trial ID.

The guest checks that loopback is its sole interface, checks the local route,
rejects routes to metadata, the QEMU gateway and a public address, and reads
back a trial ID written to the overlay. The probe requires the exact
`isolation.txt <trial-hex> loopback-only overlay-ok` serial line and stores
that record in CAS. After Batch reports success, repeat the submission with
`--grade <trial-id>`. The operator checks the probe state once. The separate
grader reads the expected digest and compares the bytes. A successful grader
demonstrates the synthetic handoff. Desktop fidelity remains untested.
