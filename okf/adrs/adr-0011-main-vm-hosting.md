---
type: adr
title: "ADR-0011: Production on One Main VM, Released Nightly Through a Bucket"
description: "Production leaves the laptop for one e2-standard-2 VM behind a Cloudflare tunnel, on hosted Temporal and the KMS vault; merges build images, and a nightly window migrates and releases them through a bucket the VM polls."
resource: "infra/control-plane/dev/main_vm.tf"
tags:
  - adr
  - hosting
  - gcp
  - release
  - security
timestamp: "2026-09-29T00:50:00Z"
status: stable
sources:
  - "infra/control-plane/dev/main_vm.tf"
  - "infra/control-plane/dev/deployer.tf"
  - "infra/control-plane/dev/network_app.tf"
  - "infra/control-plane/dev/vault.tf"
  - "infra/main-vm/compose.yaml"
  - "infra/main-vm/startup.sh"
  - "infra/main-vm/ge-release.sh"
  - "infra/main-vm/set-release.sh"
  - ".github/workflows/build-images.yml"
  - ".github/workflows/release-window.yml"
  - ".github/workflows/migrate-database.yml"
  - ".github/workflows/deploy.yml"
verified:
  by: "claude/main-vm-3-release"
  at: "2026-09-29T00:50:00Z"
  details: "Written for layer 3 of the main-VM plan: each decision read against the Terraform, the VM scripts and the four workflows as built; the Cloudflare tunnel and redirects were created and checked live."
  method: "PR 527 third round (2026-09-29): the consequence now says any release, not only a rollback, is refused across a different Alembic head or while a failed newest migration run leaves the head unknown; read against deploy.yml and last-release.sh. Earlier: Main VM layer 3 (2026-09-28): read against main_vm.tf, deployer.tf (release bucket, getGuestAttributes only), network_app.tf, vault.tf, infra/main-vm/*, and build-images.yml, release-window.yml, migrate-database.yml and deploy.yml; terraform test 4 runs and the watcher, set-release and workflow suites green; tunnel ge-main answered 530 (no connector yet) and the three redirect names answered 301 on 2026-09-28."
  status: pass
related:
  - "okf/adrs/adr-0010-invite-only-hosted-dev.md"
  - "okf/runbooks/main-vm.md"
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/temporal-server.md"
depends_on:
  - "okf/adrs/adr-0010-invite-only-hosted-dev.md"
---

# ADR-0011: Production on One Main VM, Released Nightly Through a Bucket

## Status

Accepted. Supersedes decision 4 of [ADR-0010](adr-0010-invite-only-hosted-dev.md).

## Date

2026-09-28

## Context

Production ran on the owner's laptop: API, web, worker, orchestrator, the file
credential vault and the run data. PR 503 moved job execution onto a hosted Temporal
server, and ADR-0010 planned one e2-medium VM for invited friends with its own Temporal
dev server and Caddy. The owner wants the laptop to stop being production, friends and
the owner on one site, and to release from the Mac or on a timer, not on every merge.

## Decision

1. **One VM is production and the friends' site.** `ge-dev-main` is an e2-standard-2
   running the API, web, worker, identity sync and the Cloud SQL proxy under compose.
   It has no external IP: egress is Cloud NAT and SSH is IAP with OS Login.
2. **A Cloudflare named tunnel is the edge.** The remotely managed tunnel `ge-main`
   routes `general-environments.ai` to the web on `127.0.0.1:3000`; `genenvs.ai` and
   both `www` names redirect to it with a 301. No port is open to the internet.
3. **The worker uses the hosted Temporal server over VPC peering.** Each process
   presents its own client certificate, kept as one Secret Manager version holding
   certificate then key, so a half-finished rotation never pairs mismatched halves.
4. **Credentials are in the KMS vault**, a bucket with no object versions or soft
   delete, so a revoked secret leaves no copy.
5. **The dataset orchestrator runs natively on beast**, which builds images, from a
   worktree pinned to the released commit.
6. **Merges build; a nightly window releases.** Build images makes both images for each
   merge, tagged by commit. The release window (07:00 UTC, or started from the Mac)
   triggers Migrate database, which triggers Deploy. Deploy reuses the merge's images
   by digest and releases `main`. Merges never migrate, so production's code and schema
   change in the same window.
7. **The VM pulls its release.** Deploy writes `release.json` (commit, digests, Alembic
   head) to a private bucket with a generation precondition. The VM polls it every 30 s
   with its own read-only identity and reports the generation it applied as a guest
   attribute. The deployer can write that bucket and read the report, nothing else.

## Alternatives considered

- **API and web on Cloud Run, worker on a VM.** Rejected for now: two deploy paths and
  a public API surface, for traffic one VM serves.
- **Two VMs (friends and production).** Rejected: the same code and database twice.
- **Tailscale on the VM to reach Temporal.** Rejected: peering needs no auth key on the
  VM and keeps Temporal's frontend on private addresses.
- **Deploy on every merge.** Rejected by the owner: beast lags, and releases should be
  deliberate or nightly.
- **Releases through instance metadata.** Rejected in PR 525's review: `setMetadata`
  cannot be limited to one key, so a deploy token could rewrite `startup-script`,
  which runs as root at boot.

## Consequences

- The laptop runs no worker or orchestrator against production; local development
  uses its own deployment name or database and the local Temporal dev server.
- A migration merged today reaches production in the next window, with the code that
  needs it; that window's release waits for the owner to approve the migration
  environment. A rollback reuses an earlier release's recorded digests. Any release is
  refused across a different Alembic head, or while the newest migration run's outcome
  leaves the head unknown.
- The nightly window depends on the schedule's actor being the owner (the last to
  change its cron), since Migrate database admits only the owner's actor id.
- A release waits up to 30 s for the VM's next poll; overlapping releases are refused
  rather than one replacing the other.
- The VM has no docker worker, so gates and image builds stay on local stacks and beast.
