---
type: adr
title: "ADR-0071: An offline task image builds on Docker's own builder"
description: "On a GCP Batch VM, a source task whose build network is `mode = \"none\"` builds on the daemon's default builder with `--network none`, so the image is written once, into the daemon's store."
resource: "packages/ge-core/src/ge_core/harbor/image_build.py"
tags: [adr, source-builds, buildkit, disk]
status: stable
timestamp: "2026-12-21"
sources:
  - "packages/ge-core/src/ge_core/harbor/image_build.py"
  - "packages/ge-core/src/ge_core/harbor/source_approval.py"
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
related:
  - "okf/architectures/source-build-network.md"
  - "okf/architectures/source-image-approval.md"
---

# ADR-0071: An offline task image builds on Docker's own builder

Agreed in [STA-1103](https://linear.app/standard-environments/issue/STA-1103) on 2026-12-20: "yep we can pull no network builds just might have to add to allow list".

## Decision

On a GCP Batch VM, a source task whose `metadata.ge.build_network` is `mode = "none"` builds on the daemon's `default` builder with `--network none`. No `docker-container` builder, build network or OCI layout is created for it. A verifier recipe `FROM` the task image reads it from the daemon's store by its build tag. The source policy allows exactly that tag beside the approved digests.

The Batch phase runner marks its daemon as the job's own (`source_build_owns_daemon`). Every other lane, such as a shared local Docker host, keeps the limited `docker-container` builder for offline tasks too, with `--network none`. That marker says where the build ran, so it is not part of a run's identity.

## Why

A `docker-container` builder keeps every layer in its own store and loads a second copy into the daemon. On a 51.7 GiB CyBench image that peaked at 103.5 GiB. The default builder writes straight into the daemon's store: the same build peaked at 51.98 GiB on beast (2026-12-20).

## What changes for offline builds

- **Base pulls.** The daemon pulls approved bases on the VM's own network, not through the registry-only build proxy. `EXPERIMENTAL_BUILDKIT_SOURCE_POLICY` still holds every base to its approved digest on the default builder: an unapproved `FROM` is denied (checked on Docker 29.10.1, buildx 0.39.1). Batch VMs already allow all egress (`ge-batch-allow-egress`), so no allowlist row is needed.
- **RUN steps.** These stay offline, as before (`--network none`).
- **Limits.** The default builder takes no `cpus` or `memory_mb` limit. On a Batch VM the job owns the whole machine, and that is why only that lane uses it. A shared daemon keeps the limited builder, so one task cannot starve the others there (Codex security review on PR #4250, 2026-12-21).
- **Build cache.** The default builder's cache stays with the daemon after the image is removed. A single-stage build leaves nothing beside its image: the CyBench spike held the same 51.98 GiB it peaked at. A multi-stage build keeps its earlier stages until the daemon's builder GC frees them. A Batch VM runs one job, so another task never reads that cache there. It is not pruned, because a global prune would also clear other builds' cache on a shared daemon.

## Not covered

Allowlist tasks keep the `docker-container` builder behind the build network. The default builder accepts only the `default`, `host` and `none` networks, so moving them needs the build proxy's egress rules on the default bridge. That is a separate egress-boundary change.
